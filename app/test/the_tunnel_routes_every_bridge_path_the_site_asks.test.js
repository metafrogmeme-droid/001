'use strict';
/**
 * Every bridge path the website asks for is one the tunnel routes to the bridge.
 *
 * The Cloudflare tunnel sends the bridge's paths to :8000 with one regex per
 * hostname, `^/(insight|patterns|lab|health)`. The Patterns tab asked the
 * bridge for /chartpatterns/feed, which that regex does not match, so the
 * tunnel's catch-all (http_status:404, an empty body) answered, and the tab
 * could not load while the bridge served the feed fine. Nothing in CI knew
 * which paths the website asks, or which ones the tunnel routes.
 *
 * docs/DEPLOY_COMMANDS.md now documents the rule. This test reads that regex,
 * reads every bridge path the website's code asks for, and fails on a path the
 * regex does not route. A new relay to a new bridge path fails here until the
 * regex in the doc names it, and the doc is the operator's instruction for the
 * tunnel.
 *
 * WHAT COUNTS AS ASKING THE BRIDGE. A module under app/ (not its tests or the
 * browser's files) that reads process.env.BOT_API_URL. Its bridge bases are
 * the names assigned from that variable, and a parameter of the module's own
 * function when it is called with one (relayTo(BOT_API_URL)). Each use of a
 * base is read as one of:
 *
 *   `${base}/path…` or base + '/path…'   the literal path
 *   `${base}${path}` or base + path      a relayed path: the literal path
 *                                         arguments of the module's own
 *                                         functions (relay('GET', '/lab/meta'),
 *                                         serve('/chartpatterns/feed'))
 *   its declaration, a parameter, !base, a call fn(base) to the module's own
 *                                         function: not a request
 *
 * Any other use is a shape this test cannot read, and fails, as does a module
 * that reads the variable and yields no path. Unreadable is never zero.
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { codeOnly } = require('./helpers/code_only');

const APP = path.join(__dirname, '..');
const DOC = path.join(APP, '..', 'docs', 'DEPLOY_COMMANDS.md');
const BRIDGE_SERVICE = 'http://localhost:8000';
const BLOCK_HEADER = '# cloudflared ingress: the bridge rules';
const ENV = 'process.env.BOT_API_URL';
const ID = '[A-Za-z_$][\\w$]*';

// ── the documented rule ─────────────────────────────────────────────────────

function ingressRules(doc) {
  const blocks = [...doc.matchAll(/```yaml\n([\s\S]*?)```/g)].map((m) => m[1])
    .filter((b) => b.startsWith(BLOCK_HEADER));
  assert.equal(blocks.length, 1, `one yaml block in the deploy doc starts "${BLOCK_HEADER}"`);
  const rules = [];
  for (const line of blocks[0].split('\n')) {
    const m = line.match(/^\s*(-\s+)?(hostname|path|service):\s*(\S+)\s*$/);
    if (!m) continue;
    if (m[1]) rules.push({});
    assert.ok(rules.length, `a key before the first rule: ${line}`);
    rules[rules.length - 1][m[2]] = m[3];
  }
  return rules;
}

/** The one path regex every bridge rule carries. */
function bridgeRegex(rules) {
  const bridge = rules.filter((r) => r.service === BRIDGE_SERVICE);
  assert.ok(bridge.length > 0, 'the doc names at least one rule to the bridge');
  const paths = [...new Set(bridge.map((r) => r.path))];
  assert.equal(paths.length, 1, `every bridge rule carries the same path regex: ${paths.join(' , ')}`);
  return paths[0];
}

// ── what the website asks ───────────────────────────────────────────────────

function sourceFiles(dir, out = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    if (['node_modules', 'test', 'public'].includes(e.name)) continue;
    const p = path.join(dir, e.name);
    if (e.isDirectory()) sourceFiles(p, out);
    else if (e.name.endsWith('.js')) out.push(p);
  }
  return out;
}

function escapeRe(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function ownFunctions(code) {
  return new Set([...code.matchAll(new RegExp(`\\bfunction\\s+(${ID})`, 'g'))].map((m) => m[1]));
}

/**
 * The bridge paths one module's code asks for, and every use of a bridge base
 * it could not read. null when the module does not read BOT_API_URL.
 */
function bridgeAsks(code) {
  if (!code.includes(ENV)) return null;
  const own = ownFunctions(code);
  const bases = new Set([ENV]);
  for (const m of code.matchAll(new RegExp(`\\b(?:const|let|var)\\s+(${ID})\\s*=[^;]*?${escapeRe(ENV)}`, 'g'))) bases.add(m[1]);
  const params = new Set();
  for (let grew = true; grew;) {
    grew = false;
    for (const m of code.matchAll(new RegExp(`\\bfunction\\s+(${ID})\\s*\\(\\s*(${ID})`, 'g'))) {
      const [, fn, param] = m;
      if (bases.has(param)) continue;
      for (const b of bases) {
        if (new RegExp(`(?<![.\\w$])${escapeRe(fn)}\\(\\s*${escapeRe(b)}\\s*\\)`).test(code)) {
          bases.add(param);
          params.add(param);
          grew = true;
          break;
        }
      }
    }
  }

  const paths = [];
  const unread = [];
  let relayed = false;
  for (const b of bases) {
    const B = escapeRe(b);
    const lead = b === ENV ? '(?<![\\w$])' : '(?<![.\\w$])';
    for (const m of code.matchAll(new RegExp(`${lead}${B}(?![\\w$])`, 'g'))) {
      const before = code.slice(Math.max(0, m.index - 80), m.index);
      const after = code.slice(m.index + b.length, m.index + b.length + 80);
      const lit = (s) => s.match(/^(\/[^`'"?$\s]*)/);
      if (/\$\{\s*$/.test(before) && /^\s*\}/.test(after)) {
        const rest = after.replace(/^\s*\}/, '');
        if (lit(rest)) paths.push(lit(rest)[1]);
        else if (new RegExp(`^\\$\\{\\s*${ID}\\s*\\}`).test(rest)) relayed = true;
        else unread.push(`\${${b}}${rest.slice(0, 30)}`);
      } else if (/^\s*\+/.test(after)) {
        const rest = after.replace(/^\s*\+\s*/, '');
        const q = rest.match(/^['"`](\/[^`'"?$\s]*)/);
        if (q) paths.push(q[1]);
        else if (new RegExp(`^${ID}`).test(rest)) relayed = true;
        else unread.push(`${b} + ${rest.slice(0, 30)}`);
      } else if (b !== ENV && new RegExp(`\\b(?:const|let|var)\\s+$`).test(before)) {
        // its declaration
      } else if (b === ENV && new RegExp(`\\b(?:const|let|var)\\s+(${ID})\\s*=[^;]*$`).test(before)) {
        // the initializer of a base
      } else if (params.has(b) && new RegExp(`\\bfunction\\s+${ID}\\s*\\(\\s*$`).test(before)) {
        // a parameter of the module's own function
      } else if (/!\s*$/.test(before)) {
        // a test for unset
      } else if (new RegExp(`(?<![.\\w$])(${ID})\\(\\s*$`).test(before) && /^\s*\)/.test(after)
        && own.has(before.match(new RegExp(`(${ID})\\(\\s*$`))[1])) {
        // handed to the module's own function, whose parameter is a base
      } else {
        unread.push(`${before.slice(-30)}⟨${b}⟩${after.slice(0, 30)}`.replace(/\s+/g, ' '));
      }
    }
  }
  if (relayed) {
    let found = 0;
    for (const fn of own) {
      const re = new RegExp(`(?<![.\\w$])${escapeRe(fn)}\\(\\s*(?:(['"\`])[^'"\`]*\\1\\s*,\\s*)?['"\`](\\/[^\`'"?$\\s]*)`, 'g');
      for (const m of code.matchAll(re)) { paths.push(m[2]); found += 1; }
    }
    if (!found) unread.push('a relayed path, and no literal path handed to the module\'s own functions');
  }
  return { paths: [...new Set(paths)].sort(), unread };
}

function siteAsks() {
  const out = [];
  for (const file of sourceFiles(APP)) {
    const asks = bridgeAsks(codeOnly(fs.readFileSync(file, 'utf8')));
    if (asks) out.push(Object.assign({ file: path.relative(APP, file) }, asks));
  }
  return out;
}

// ── the holds ───────────────────────────────────────────────────────────────

test('every bridge path the website asks for is routed to the bridge by the documented tunnel rule', () => {
  const regex = new RegExp(bridgeRegex(ingressRules(fs.readFileSync(DOC, 'utf8'))));
  const asks = siteAsks();
  assert.ok(asks.length > 0, 'no module reads BOT_API_URL: the scan read nothing');
  for (const a of asks) {
    assert.deepEqual(a.unread, [], `${a.file}: a use of the bridge address this test cannot read`);
    assert.ok(a.paths.length > 0, `${a.file} reads BOT_API_URL and asks for no path this test can find`);
  }
  const misses = asks.flatMap((a) => a.paths.filter((p) => !regex.test(p)).map((p) => `${a.file} asks ${p}`));
  assert.deepEqual(misses, [], `bridge paths the tunnel rule ${regex} does not route: add each name to the regex in docs/DEPLOY_COMMANDS.md and to the tunnel`);
  const all = asks.flatMap((a) => a.paths);
  for (const p of ['/chartpatterns/feed', '/chartpatterns/scoreboard', '/health']) assert.ok(all.includes(p), p);
});

test('the doc\'s rule is on both hostnames, and the catch-all is the tunnel\'s own 404, last', () => {
  const rules = ingressRules(fs.readFileSync(DOC, 'utf8'));
  const hosts = rules.filter((r) => r.service === BRIDGE_SERVICE).map((r) => r.hostname).sort();
  assert.deepEqual(hosts, ['api.humanoid-traders.com', 'gw.humanoid-traders.com']);
  assert.deepEqual(rules[rules.length - 1], { service: 'http_status:404' });
});

test('the rule before the fix fails exactly the pattern feed\'s paths: this test would have caught the outage', () => {
  const now = bridgeRegex(ingressRules(fs.readFileSync(DOC, 'utf8')));
  const before = now.replace('|chartpatterns', '');
  assert.equal(before, '^/(insight|patterns|lab|health)');
  const re = new RegExp(before);
  const failing = siteAsks().flatMap((a) => a.paths).filter((p) => !re.test(p)).sort();
  assert.deepEqual(failing, ['/chartpatterns/feed', '/chartpatterns/scoreboard']);
});

test('each shape is read, and a shape the test cannot read is reported, never skipped', () => {
  const read = (src) => bridgeAsks(src);
  const E = 'process.env.BOT_API_URL';
  // read: a literal path, a concatenation, a relay through the module's own function
  assert.deepEqual(read(`const U = (${E} || 'x'); fetch(\`\${U}/blackswan?x=1\`);`), { paths: ['/blackswan'], unread: [] });
  assert.deepEqual(read(`const U = ${E}; get(U + '/sentiment');`), { paths: ['/sentiment'], unread: [] });
  assert.deepEqual(read(`const U = ${E}; function call(m, p) { return fetch(\`\${U}\${p}\`); } call('GET', '/news/top');`),
    { paths: ['/news/top'], unread: [] });
  assert.deepEqual(read(`const U = ${E}; function to(base) { return (p) => fetch(\`\${base}\${p}\`); } const r = to(U); function serve(p) { return r(p); } serve('/a/b');`),
    { paths: ['/a/b'], unread: [] });
  assert.deepEqual(read(`async function ping() { const base = String(${E} || ''); if (!base) return 0; return fetch(\`\${base}/health\`); }`),
    { paths: ['/health'], unread: [] });
  // reported: a URL built some other way, a relay with no literal, the variable read inline
  assert.equal(read(`const U = ${E}; fetch(new URL('/x', U));`).unread.length, 1);
  assert.deepEqual(read(`const U = ${E}; function call(p) { return fetch(\`\${U}\${p}\`); } call(somePath);`).unread,
    ['a relayed path, and no literal path handed to the module\'s own functions']);
  assert.equal(read(`fetch(\`\${${E}}/inline\`);`).paths[0], '/inline');
  assert.equal(read(`fetch(String(${E}));`).unread.length, 1);
  // and a module that never reads the variable is not a bridge client
  assert.equal(read(`const x = process.env.OTHER; fetch(\`\${x}/y\`);`), null);
  // the doc's regex refuses what it should
  const re = new RegExp(bridgeRegex(ingressRules(fs.readFileSync(DOC, 'utf8'))));
  for (const p of ['/blackswan', '/sentiment', '/news/top', '/gateway/health']) assert.equal(re.test(p), false, p);
});

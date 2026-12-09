'use strict';
/**
 * THE PUBLIC WORDING RULE (the owner, 7 December 2026).
 *
 *   1. Public site copy never says "safe" or "safety", nor a word built on
 *      them ("unsafe", "safely", "safer", "fail-safe", "safeguard"). Such a
 *      word is a claim, and the site makes none: a check reads, it does not
 *      vouch. The landing page's "Safety" door is "Protection".
 *   2. Public site copy names no token of ours. The /token page is still
 *      served to anyone who has its address, but nothing on the site links to
 *      it, the sitemap does not offer it, and no other page names $RCLAW.
 *   3. A check that compares an order with the person's own rule answers in
 *      one of three sentences, the ones bot/claw_guard/verdicts.py builds:
 *      "Blocked by your rule: …", "Allowed: within your limits",
 *      "Needs your OK: …". On the website that check is the Arena's armed
 *      envelope (lib/envelope_guard.js), and its refusal is the first kind.
 *
 * WHAT "PUBLIC SITE COPY" MEANS HERE: what the website shows a visitor or a
 * member. The dictionary (js/i18n.js, every language), every page in public/
 * (visible text, titles, alt, aria and placeholder text, meta descriptions,
 * and the strings of its inline scripts), every page script's strings, the
 * server's own strings (the pages and panels it renders, the MCP tool list
 * /developers prints live, its emails), the lists it reads from data/ (the
 * airdrop radar's campaigns, the /tools cards), the served docs and lessons,
 * the legal pages, the install manifest and llms.txt.
 *
 * WHAT IT IS NOT, stated so the coverage is not read as wider than it is:
 *
 *   - Identifiers. A string with no space that starts lower-case ('safe' as a
 *     stored answer, 'agent-safety' as a category id, a path, a file name) is
 *     read as a key, not as copy; so is code in a doc (`token_safety.py`).
 *     A capitalised one-word string ('Safety') is read as copy.
 *   - CSS and CSP keywords: env(safe-area-inset-*) and 'unsafe-inline'.
 *   - "token" as the thing an allowance scanner reads, a link code or an API
 *     credential. Rule 2 is about OUR token: $RCLAW, its page, its roadmap,
 *     its tier gate.
 *   - The named exceptions below, each with its reason. Every list is
 *     two-way: an exception that no longer matches anything fails, so a list
 *     cannot outlive the copy it excused.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const { codeOnly, startsRegex } = require('./helpers/code_only');

const APP = path.join(__dirname, '..');
const REPO = path.join(APP, '..');
const rel = (p) => path.relative(REPO, p).split(path.sep).join('/');
const read = (p) => fs.readFileSync(p, 'utf8');

/** "safe", "safety" and the words built on them. `safeTransferFrom` is a function name and does not match. */
const SAFE_WORD = /\b(?:un|fail-?)?safe(?:ty|ties|ly|r|st|guards?|guarded|guarding)?\b/i;
/** Our token, its page, its roadmap and its tier gate, by every name the site has used. */
const OUR_TOKEN = /\$?\bRCLAW\b|\$CLAW\b|\btoken (?:page|roadmap)s?\b|\btoken[- ]tier\b|\btoken gate\b/i;
/** A link to the token page: relative, or on the site's own host. Not /tokens, /token-x, /api/token. */
const TOKEN_LINK = /(?:^|[^\w/.-])(?:(?:https?:\/\/)?(?:www\.)?humanoid-traders\.com)?\/token(?![\w-])/i;
/** Keywords that spell "safe" without saying it. */
const NOT_COPY = /env\(\s*safe-area-inset-[a-z]+\s*\)|safe-area-inset-[a-z]+|'unsafe-(?:inline|eval|hashes)'/gi;

// ── Reading copy out of each kind of file ───────────────────────────────────

function lineOf(src, offset) {
  let n = 1;
  for (let i = 0; i < offset; i += 1) if (src.charCodeAt(i) === 10) n += 1;
  return n;
}

/** Does a `/` at s[i] open a regex? code_only's own reading, given the code just before it. */
function regexAt(s, i) {
  let k = i - 1;
  while (k >= 0 && /\s/.test(s[k])) k -= 1;
  return startsRegex(s.slice(Math.max(0, k - 24), k + 1));
}

/** Where a regex literal opening at s[i] ends, or -1 when it is a division after all. */
function regexEnd(s, i) {
  let j = i + 1;
  let inClass = false;
  while (j < s.length) {
    const ch = s[j];
    if (ch === '\\') { j += 2; continue; }
    if (ch === '\n') return -1;
    if (inClass) { if (ch === ']') inClass = false; } else if (ch === '[') inClass = true;
    else if (ch === '/') { j += 1; while (j < s.length && /[a-z]/i.test(s[j])) j += 1; return j; }
    j += 1;
  }
  return -1;
}

/**
 * Every string and template literal in a JS source, as {text, line}. Comments
 * are gone first (code_only), regex literals are stepped over (a quote in a
 * character class opens no string), and a template's `${…}` is code: its own
 * strings are read as literals of their own, and the template keeps "…".
 */
function literals(src) {
  const s = codeOnly(src);
  const found = [];
  const stack = [];
  let line = 1;
  let i = 0;
  while (i < s.length) {
    const c = s[i];
    const top = stack[stack.length - 1];
    if (top && top.kind === 'tmpl') {
      if (c === '\\') { if (s[i + 1] === '\n') line += 1; top.text += s.slice(i, i + 2); i += 2; continue; }
      if (c === '$' && s[i + 1] === '{') { top.text += '…'; stack.push({ kind: 'expr', depth: 0 }); i += 2; continue; }
      if (c === '`') { stack.pop(); found.push({ text: top.text, line: top.line }); i += 1; continue; }
      if (c === '\n') line += 1;
      top.text += c; i += 1; continue;
    }
    if (c === '\n') { line += 1; i += 1; continue; }
    if (c === '/' && regexAt(s, i)) {
      const j = regexEnd(s, i);
      if (j > 0) { i = j; continue; }
    }
    if (c === '`') { stack.push({ kind: 'tmpl', text: '', line }); i += 1; continue; }
    if (c === "'" || c === '"') {
      let j = i + 1;
      while (j < s.length && s[j] !== c && s[j] !== '\n') j += s[j] === '\\' ? 2 : 1;
      found.push({ text: s.slice(i + 1, j), line });
      i = s[j] === c ? j + 1 : j;
      continue;
    }
    if (top && top.kind === 'expr') {
      if (c === '{') top.depth += 1;
      else if (c === '}') {
        if (top.depth === 0) { stack.pop(); i += 1; continue; }
        top.depth -= 1;
      }
    }
    i += 1;
  }
  return found;
}

/** A literal is copy unless it is one lower-case token: a key, an id, a path. */
function isCopy(text) {
  const t = text.trim();
  return /\s/.test(t) || /^[A-Z]/.test(t);
}

const ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', '#39': "'", nbsp: ' ', rsquo: '’', lsquo: '‘', mdash: '—', ndash: '–', hellip: '…' };
const decode = (t) => t.replace(/&([a-z]+|#\d+);/gi, (m, e) => ENTITIES[e] || m);
const blank = (m) => m.replace(/[^\n]/g, ' ');

/**
 * The copy of an HTML document, as {text, line}: the text between tags, the
 * attributes a person reads, and the strings of its inline scripts. Styles
 * and comments are not copy.
 */
function htmlCopy(src) {
  const out = [];
  src.replace(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi, (m, attrs, body, offset) => {
    if (/\bsrc\s*=/i.test(attrs)) return m;
    const base = lineOf(src, offset + m.indexOf('>') + 1);
    for (const l of literals(body)) if (isCopy(l.text)) out.push({ text: l.text, line: base + l.line - 1 });
    return m;
  });
  const shell = src.replace(/<script\b[\s\S]*?<\/script>|<style\b[\s\S]*?<\/style>|<!--[\s\S]*?-->/gi, blank);
  const attrRe = /\s(?:alt|title|aria-label|placeholder|content|label|value)\s*=\s*"([^"]*)"/gi;
  let m;
  while ((m = attrRe.exec(shell))) out.push({ text: decode(m[1]), line: lineOf(shell, m.index) });
  shell.replace(/<[^>]*>/g, blank).split('\n').forEach((l, i) => {
    if (l.trim()) out.push({ text: decode(l), line: i + 1 });
  });
  return out;
}

/** Markdown prose, as {text, line}: code is a name, not a claim, and a link's address is not its text. */
function prose(md, { keepUrls = false } = {}) {
  let s = md.replace(/^(```|~~~)[^\n]*\n[\s\S]*?^\1[^\n]*$/gm, blank).replace(/`[^`\n]*`/g, blank);
  if (!keepUrls) s = s.replace(/\]\([^)\s]*\)/g, blank).replace(/https?:\/\/\S+/g, blank);
  return s.split('\n').map((text, i) => ({ text, line: i + 1 })).filter((l) => l.text.trim());
}

/** Every string value in a JSON document, as {text, line: 0}. */
function jsonStrings(src) {
  const out = [];
  (function walk(v) {
    if (typeof v === 'string') out.push({ text: v, line: 0 });
    else if (Array.isArray(v)) v.forEach(walk);
    else if (v && typeof v === 'object') Object.values(v).forEach(walk);
  }(JSON.parse(src)));
  return out;
}

// ── The sources ─────────────────────────────────────────────────────────────

function walk(dir, keep, out = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (!['node_modules', 'vendor', 'test', 'i18n', 'pi-i18n'].includes(e.name)) walk(p, keep, out);
    } else if (keep.test(e.name)) out.push(p);
  }
  return out;
}

const PUBLIC = path.join(APP, 'public');
const CONTENT = path.join(APP, 'content');
const GENERATED_I18N = /^i18n(?:-core)?\.js$/;

/** Every file the site serves or renders copy from, with the copy read out of it. */
function sources() {
  const out = [];
  for (const f of walk(PUBLIC, /\.html$/)) out.push({ file: rel(f), kind: 'page', raw: read(f), copy: htmlCopy(read(f)) });
  for (const f of walk(path.join(PUBLIC, 'js'), /\.js$/)) {
    if (GENERATED_I18N.test(path.basename(f))) continue;
    out.push({ file: rel(f), kind: 'script', raw: read(f), copy: literals(read(f)).filter((l) => isCopy(l.text)) });
  }
  const server = [...walk(path.join(APP, 'lib'), /\.js$/), ...walk(path.join(APP, 'routes'), /\.js$/),
    path.join(APP, 'server.js'), path.join(APP, 'auth.js')];
  for (const f of server) out.push({ file: rel(f), kind: 'server', raw: read(f), copy: literals(read(f)).filter((l) => isCopy(l.text)) });
  for (const f of walk(PUBLIC, /\.(?:json|webmanifest)$/)) out.push({ file: rel(f), kind: 'data', raw: read(f), copy: jsonStrings(read(f)) });
  for (const f of walk(path.join(APP, 'i18n'), /\.json$/)) out.push({ file: rel(f), kind: 'data', raw: read(f), copy: jsonStrings(read(f)) });
  for (const f of walk(path.join(APP, 'data'), /\.json$/)) out.push({ file: rel(f), kind: 'data', raw: read(f), copy: jsonStrings(read(f)) });
  for (const f of walk(PUBLIC, /\.txt$/)) out.push({ file: rel(f), kind: 'text', raw: read(f), copy: read(f).split('\n').map((text, i) => ({ text, line: i + 1 })) });
  for (const f of walk(CONTENT, /\.md$/)) out.push({ file: rel(f), kind: 'doc', raw: read(f), copy: prose(read(f)), linked: prose(read(f), { keepUrls: true }) });
  for (const f of walk(CONTENT, /\.html$/)) out.push({ file: rel(f), kind: 'page', raw: read(f), copy: htmlCopy(read(f)) });
  return out;
}

const SOURCES = sources();

// ── The exceptions, each with its reason ────────────────────────────────────

const GAME_FLAG = 'behind SCAM_OR_SAFE_V0, off unless it is set and an admin preview until then. '
  + 'The game is named for the call a player makes; its name is the owner\'s to change before it opens.';
const SAFE_EXCEPTIONS = {
  'app/public/js/scam-or-safe.js': GAME_FLAG,
  'app/routes/scam_or_safe.js': GAME_FLAG,
  'app/routes/scam_page.js': GAME_FLAG,
};

const TOKEN_PAGE = 'the /token page itself and the reads that draw it: served to anyone with its address, linked from nowhere.';
const TOKEN_EXCEPTIONS = {
  'app/public/token.html': TOKEN_PAGE,
  'app/public/js/token-page.js': TOKEN_PAGE,
  'app/lib/token_pool.js': TOKEN_PAGE,
  'app/public/js/plan-card-model.js': 'a member\'s own plan card, which names the stake only when the operator has '
    + 'turned the stake route on (the bot\'s TOKEN_TIER_GATE_ENABLED, off by default).',
};
/** The one line of the server that is not a link: the route that still serves the page. */
const TOKEN_ROUTE = /^app\.get\('\/token',/m;

/** The dictionary keys only the token page reads. */
const TOKEN_KEYS = /^tok\./;

function hitsFor(pattern, sourcesToRead, exceptions, pick = (src) => src.copy) {
  const hits = [];
  const excused = new Set();
  for (const src of sourcesToRead) {
    for (const piece of pick(src) || []) {
      const text = piece.text.replace(NOT_COPY, ' ');
      if (!pattern.test(text)) continue;
      if (exceptions[src.file]) { excused.add(src.file); continue; }
      hits.push(`${src.file}:${piece.line}: ${text.trim().slice(0, 140)}`);
    }
  }
  return { hits, excused };
}

function assertExceptionsAreLive(exceptions, excused, what) {
  for (const [file, why] of Object.entries(exceptions)) {
    assert.ok(why && why.length > 40, `${file}: an exception needs a reason a reviewer can check`);
    assert.ok(excused.has(file), `${file} is excused from ${what} but no longer says it: remove the exception`);
  }
}

// ── The instruments, held to what they claim ────────────────────────────────

test('the word and the token patterns match what they name, and only that', () => {
  for (const w of ['safe', 'Safety', 'unsafe', 'fail-safe', 'failsafe', 'safely', 'safer', 'safest', 'safeguards']) {
    assert.ok(SAFE_WORD.test(`a ${w} b`), w);
  }
  for (const w of ['safeTransferFrom', 'Safari', 'chafe', 'unsafeX']) {
    assert.ok(!SAFE_WORD.test(w), w);
  }
  assert.strictEqual('padding: env(safe-area-inset-top); style-src \'unsafe-inline\''.replace(NOT_COPY, ' ').match(SAFE_WORD), null);
  for (const t of ['$RCLAW', 'RCLAW (Pro)', 'the token page', 'the $RCLAW Token Roadmap', 'token-tier gate']) {
    assert.ok(OUR_TOKEN.test(t), t);
  }
  for (const t of ['which contracts can spend your tokens', 'Generate link token', 'raw token units', 'Token mint']) {
    assert.ok(!OUR_TOKEN.test(t), t);
  }
  for (const l of ['<a href="/token">', '](https://www.humanoid-traders.com/token)', "'/token'", 'humanoid-traders.com/token#x']) {
    assert.ok(TOKEN_LINK.test(l), l);
  }
  for (const l of ['/tokens', '/api/token', 'https://solscan.io/token/abc', '/token-x', 'oauth2/token']) {
    assert.ok(!TOKEN_LINK.test(l), l);
  }
});

test('the readers see copy and skip code, comments, styles and keys', () => {
  const js = [
    '// safe in a comment',
    '/* safety in a block comment */',
    'var safe = re.test(x) && /["\']safe/.test(y);',
    'show("Safe call", \'safe\');',
    'const s = `a ${ok ? `Safety` : "no"} b`;',
  ].join('\n');
  assert.deepStrictEqual(literals(js).map((l) => l.text),
    ['Safe call', 'safe', 'Safety', 'no', 'a … b'], 'strings and nested templates, never a comment or a regex');
  assert.deepStrictEqual(literals(js).filter((l) => isCopy(l.text)).map((l) => l.text),
    ['Safe call', 'Safety', 'a … b'], 'a lower-case one-word string is a key, not copy');
  assert.strictEqual(literals(js).find((l) => l.text === 'Safety').line, 5);

  const html = '<title>T</title>\n<p class="safe-x" title="Safe here">Text</p>\n<style>.safe{}</style>\n'
    + '<!-- safe -->\n<script>var m = "the safety line";</script>\n<script src="/js/safe.js"></script>\n<p>Fine</p>';
  const texts = htmlCopy(html).map((c) => c.text.trim()).filter(Boolean);
  assert.ok(texts.includes('Safe here'), 'a title is copy');
  assert.ok(texts.includes('the safety line'), 'an inline script\'s strings are copy');
  assert.ok(texts.includes('Fine') && texts.includes('Text'));
  assert.ok(!texts.some((t) => /safe-x|\.safe|<!--|safe\.js/.test(t)), 'class names, styles, comments and src are not');

  const md = 'Use `safe_mode` here.\n```\nsafe\n```\nThe safety line, see [the page](https://x.test/safe)';
  assert.deepStrictEqual(prose(md).map((l) => l.text.replace(/\s+/g, ' ').trim()),
    ['Use here.', 'The safety line, see [the page'], 'code and a link\'s address are not prose');
});

test('the scan reads every kind of public copy, not a corner of it', () => {
  const count = (kind) => SOURCES.filter((s) => s.kind === kind).length;
  assert.ok(count('page') > 60, `pages read: ${count('page')}`);
  assert.ok(count('script') > 100, `page scripts read: ${count('script')}`);
  assert.ok(count('server') > 150, `server files read: ${count('server')}`);
  assert.ok(count('doc') > 20, `docs and lessons read: ${count('doc')}`);
  assert.ok(SOURCES.some((s) => s.file === 'app/public/manifest.json'), 'the install manifest');
  assert.ok(SOURCES.some((s) => s.file === 'app/public/llms.txt'), 'llms.txt');
  assert.ok(SOURCES.some((s) => s.file === 'app/content/site/terms/index.html'), 'the terms page');
  assert.ok(SOURCES.some((s) => s.file === 'app/routes/mcp.js'), 'the MCP tool list /developers prints');
  // Copy the server reads from a data file rather than writes in its code.
  assert.ok(SOURCES.some((s) => s.file === 'app/data/airdrop_catalog.json'), 'the airdrop radar\'s campaigns');
  assert.ok(SOURCES.some((s) => s.file === 'app/data/tools.json'), 'the /tools cards');
});

// ── Rule 1: no "safe", no "safety" ──────────────────────────────────────────

test('the dictionary never says safe or safety, in any language', () => {
  const { STRINGS, LANGS } = require('../public/js/i18n.js');
  const hits = [];
  let read_ = 0;
  for (const [key, byLang] of Object.entries(STRINGS)) {
    for (const [lang, text] of Object.entries(byLang)) {
      if (typeof text !== 'string') continue;
      read_ += 1;
      if (SAFE_WORD.test(text.replace(NOT_COPY, ' '))) hits.push(`${key} [${lang}]: ${text.slice(0, 100)}`);
    }
  }
  assert.ok(read_ > 20000 && LANGS.length === 14, `the scan read the dictionary (${read_} strings)`);
  assert.deepStrictEqual(hits, [], `${hits.length} dictionary string(s) say safe or safety`);
});

test('no page, script, server string, doc or manifest says safe or safety', () => {
  const { hits, excused } = hitsFor(SAFE_WORD, SOURCES, SAFE_EXCEPTIONS);
  assert.deepStrictEqual(hits, [], `${hits.length} place(s) in public copy say safe or safety`);
  assertExceptionsAreLive(SAFE_EXCEPTIONS, excused, 'the safe-word rule');
});

test('the one excused game is still behind its flag, off unless it is set', () => {
  const game = require('../lib/scam_or_safe');
  assert.strictEqual(game.enabled({}), false, 'the game is open by default: its copy is now public copy');
  assert.strictEqual(game.enabled({ SCAM_OR_SAFE_V0: '1' }), true, 'the flag still opens it (both arms)');
});

test('the landing page calls its fourth door Protection, in every language', () => {
  const { STRINGS, LANGS } = require('../public/js/i18n.js');
  const door = STRINGS['doors.d4_h'];
  assert.strictEqual(door.en, 'Protection');
  for (const l of LANGS) assert.ok(door[l.code] && door[l.code].trim(), `doors.d4_h has no ${l.code}`);
  // The five doors left with the 9 Dec 2026 homepage; the word lives on as
  // the heading of the footer column that opens Guardian.
  const index = read(path.join(PUBLIC, 'index.html'));
  const h = index.match(/<h2 id="fc-protect" data-i18n="doors\.d4_h">([^<]*)<\/h2>\s*<a href="([^"]+)"/);
  assert.ok(h, 'the Protection column is on the page');
  assert.strictEqual(h[1], 'Protection', 'the page\'s own text, before the dictionary loads');
  assert.strictEqual(h[2], '/guardian', 'the column still opens with Guardian');
});

// ── Rule 2: no token of ours ────────────────────────────────────────────────

test('no page, script, server string or doc names our token or links its page', () => {
  const named = hitsFor(OUR_TOKEN, SOURCES, TOKEN_EXCEPTIONS);
  const linked = hitsFor(TOKEN_LINK, SOURCES, TOKEN_EXCEPTIONS, (src) => {
    if (src.kind === 'page' || src.kind === 'text') return src.raw.split('\n').map((text, i) => ({ text, line: i + 1 }));
    if (src.kind === 'doc') return src.linked;
    const pieces = src.kind === 'data' ? src.copy : literals(src.raw);
    // The route that serves the page is not a link to it.
    if (src.file === 'app/server.js') {
      const lines = src.raw.split('\n');
      return pieces.filter((p) => !TOKEN_ROUTE.test(lines[p.line - 1] || ''));
    }
    return pieces;
  });
  assert.deepStrictEqual(named.hits, [], `${named.hits.length} place(s) name our token`);
  assert.deepStrictEqual(linked.hits, [], `${linked.hits.length} place(s) link the token page`);
  assertExceptionsAreLive(TOKEN_EXCEPTIONS, new Set([...named.excused, ...linked.excused]), 'the token rule');
});

test('the dictionary names our token only in the keys the token page reads', () => {
  const { STRINGS } = require('../public/js/i18n.js');
  const hits = Object.entries(STRINGS)
    .filter(([key, byLang]) => !TOKEN_KEYS.test(key) && Object.values(byLang).some((t) => typeof t === 'string' && OUR_TOKEN.test(t)))
    .map(([key]) => key);
  assert.deepStrictEqual(hits, [], 'these keys name our token');
  assert.ok(!STRINGS['nav.token'], 'the nav entry for the token page is gone from the dictionary');
  // The tok.* keys are the page's own: nothing else reads one.
  const readers = SOURCES.filter((s) => !TOKEN_EXCEPTIONS[s.file] && /(?:data-i18n(?:-html)?="|['"])tok\.[a-z_]+/.test(s.raw));
  assert.deepStrictEqual(readers.map((s) => s.file), [], 'a page other than /token reads a tok.* key');
  assert.ok(Object.keys(STRINGS).some((k) => TOKEN_KEYS.test(k)), 'the token page still has its words');
});

test('the token page is unlinked, not deleted: still served, no longer offered', () => {
  const server = read(path.join(APP, 'server.js'));
  assert.match(codeOnly(server), TOKEN_ROUTE, 'the route still serves the page');
  assert.ok(fs.existsSync(path.join(PUBLIC, 'token.html')));
  const { buildSitemap } = require('../lib/sitemap');
  const xml = buildSitemap('https://www.humanoid-traders.com', []);
  assert.ok(xml.includes('<loc>https://www.humanoid-traders.com/docs</loc>'), 'the sitemap was read');
  assert.ok(!/\/token<\/loc>/.test(xml), 'the sitemap still offers the token page');
  // The landing page's "More" group still holds its other links.
  const index = read(path.join(PUBLIC, 'index.html'));
  const more = index.match(/<summary data-i18n="nav\.grp_more">[\s\S]*?<\/details>/);
  assert.ok(more && more[0].includes('href="/docs"') && more[0].includes('href="/letter"'), 'the More group');
  assert.ok(!more[0].includes('/token'), 'the More group still links the token page');
});

test('the docs table of contents serves no token page', () => {
  const { listPages } = require('../lib/docs_pages');
  const pages = listPages();
  assert.ok(pages.length > 20, 'the docs were read');
  for (const p of pages) {
    assert.ok(!OUR_TOKEN.test(p.title || ''), `/docs/${p.slug} is titled for our token`);
    assert.ok(!/token-roadmap/.test(p.file), `/docs/${p.slug} serves the token roadmap`);
  }
});

// ── Rule 3: a check against your own rule speaks in three sentences ────────

/** The sentences as the bot's order check builds them (bot/claw_guard/verdicts.py). */
function botVerdicts() {
  const src = read(path.join(REPO, 'bot', 'claw_guard', 'verdicts.py'));
  const one = (name) => {
    const m = src.match(new RegExp(`^${name} = "([^"]*)"$`, 'm'));
    assert.ok(m, `${name} is not in verdicts.py`);
    return m[1];
  };
  return { allow: one('ALLOW_TEXT'), block: one('BLOCK_PREFIX'), confirm: one('CONFIRM_PREFIX') };
}

test('the three sentences are the ones the owner named', () => {
  assert.deepStrictEqual(botVerdicts(), {
    allow: 'Allowed: within your limits', block: 'Blocked by your rule: ', confirm: 'Needs your OK: ',
  });
});

test('an armed envelope refuses in the block sentence, and lets a compliant open through', () => {
  const guard = require('../lib/envelope_guard');
  const { STRINGS, LANGS } = require('../public/js/i18n.js');
  const { block } = botVerdicts();
  assert.strictEqual(guard.BLOCK_PREFIX, block, 'the website and the bot open a refusal with the same words');
  const rules = [
    { id: 'size_max', value: 5 }, { id: 'dir_long', value: 'long_only' }, { id: 'loss_dd', value: 8 },
    { id: 'scope_majors', value: ['BTC', 'ETH'] }, { id: 'lev_max', value: 5 },
  ];
  const ok = { symbol: 'BTCUSDT', direction: 'LONG', margin: 100, leverage: 3, balance: 10000, startBalance: 10000 };
  assert.deepStrictEqual(guard.checkOpen(rules, ok), { ok: true, violations: [], unenforced: [] },
    'a compliant open is not refused (the other arm)');
  const trips = {
    size_max: { margin: 600 }, dir_long: { direction: 'SHORT' }, loss_dd: { balance: 9100 },
    scope_majors: { symbol: 'DOGEUSDT' }, lev_max: { leverage: 10 },
  };
  assert.deepStrictEqual(Object.keys(trips).sort(), [...guard.ENFORCEABLE].sort(), 'every enforceable rule is tripped once');
  for (const [id, change] of Object.entries(trips)) {
    const out = guard.checkOpen(rules, { ...ok, ...change });
    assert.strictEqual(out.ok, false, id);
    const v = out.violations.find((x) => x.id === id);
    assert.ok(v, `${id} did not refuse`);
    assert.ok(v.en.startsWith(block), `${id}: ${v.en}`);
    assert.ok(!/^Envelope:/.test(v.en));
    // The page translates the refusal by its id: the dictionary's English is the server's.
    assert.strictEqual(STRINGS[`ev.${id}`].en, v.en, `ev.${id} drifted from the server's sentence`);
    const slots = (t) => (t.match(/\{\w+\}/g) || []).sort().join(',');
    for (const l of LANGS) {
      const t = STRINGS[`ev.${id}`][l.code];
      assert.ok(t, `ev.${id} has no ${l.code}`);
      assert.strictEqual(slots(t), slots(v.en), `ev.${id} [${l.code}] lost a number`);
    }
  }
  // In every language, the five refusals open with the same words: one sentence, translated once.
  for (const l of LANGS) {
    const openers = new Set(Object.keys(trips).map((id) => STRINGS[`ev.${id}`][l.code].split(/[:：]/)[0]));
    assert.strictEqual(openers.size, 1, `${l.code}: the refusals open differently: ${[...openers].join(' | ')}`);
  }
});

// ── Rule 4: no "scam" (the owner, 9 December 2026) ──────────────────────────

/** "scam" and the words built on it. "scamper" is not one of them. */
const SCAM_WORD = /\bscam(?:s|mer|mers|my|med)?\b/i;
/** The one excused place is the game the safe-word rule already excuses, for the same reason. */
const SCAM_EXCEPTIONS = {
  'app/public/js/scam-or-safe.js': GAME_FLAG,
  'app/routes/scam_page.js': GAME_FLAG,
};

test('the scam pattern matches what it names, and only that', () => {
  for (const w of ['scam', 'Scam-lure keywords', 'giveaway scams', 'a scammer']) assert.ok(SCAM_WORD.test(w), w);
  for (const w of ['scamper', 'scampi', 'Lure keywords']) assert.ok(!SCAM_WORD.test(w), w);
});

test('the dictionary never says scam, in any language', () => {
  const { STRINGS } = require('../public/js/i18n.js');
  const hits = [];
  for (const [key, byLang] of Object.entries(STRINGS)) {
    for (const [lang, text] of Object.entries(byLang)) {
      if (typeof text === 'string' && SCAM_WORD.test(text)) hits.push(`${key} [${lang}]: ${text.slice(0, 100)}`);
    }
  }
  assert.deepStrictEqual(hits, [], `${hits.length} dictionary string(s) say scam`);
  // The firewall's lure check kept its reading and lost the word.
  assert.strictEqual(STRINGS['fw.t.lure_keywords'].en, 'Lure keywords');
});

test('no page, script, server string, doc or manifest says scam', () => {
  const { hits, excused } = hitsFor(SCAM_WORD, SOURCES, SCAM_EXCEPTIONS);
  assert.deepStrictEqual(hits, [], `${hits.length} place(s) in public copy say scam`);
  assertExceptionsAreLive(SCAM_EXCEPTIONS, excused, 'the scam-word rule');
});

// ── Rule 5: the leverage cap is 10x (the owner, 9 December 2026) ────────────

const LEVERAGE_CAP = 10;
/**
 * A leverage figure, in the words the dictionary uses for leverage in its
 * fourteen languages, followed or preceded by the figure and its sign.
 * Capture groups hold the figure.
 */
const LEVERAGE_FIGURE = new RegExp(
  '(?:leverage|\\blev\\b|apalancamiento|levier|hebel|\\bleva\\b|alavancagem|hefboom|kaldıraç|плечо|레버리지|レバレッジ|槓桿|杠杆|लेवरेज|leverage|رافعة)'
  + '[^.。;]{0,30}?(\\d+)\\s*(?:x|×|倍|배)(?![a-z0-9])'
  + '|(\\d+)\\s*(?:x|×)\\s*(?:max(?:imum)?\\s+)?leverage', 'gi');
const LEVERAGE_EXCEPTIONS = {
  'app/content/learn/04-leverage-and-liquidation.md': 'a Study Room quiz question on liquidation arithmetic '
    + '("At 25x leverage, roughly what adverse move liquidates…"): it teaches why high leverage liquidates, it offers no 25x.',
};

function figuresOver(text) {
  const over = [];
  for (const m of String(text).matchAll(LEVERAGE_FIGURE)) {
    const n = Number(m[1] || m[2]);
    if (n > LEVERAGE_CAP) over.push(m[0]);
  }
  return over;
}

test('the leverage pattern reads a figure in each language, and only above the cap is a hit', () => {
  assert.deepStrictEqual(figuresOver('Fills at live prices, leverage up to 20×, liquidations'), ['leverage up to 20×']);
  assert.deepStrictEqual(figuresOver('20x max leverage'), ['20x max leverage']);
  assert.deepStrictEqual(figuresOver('レバレッジは最大20倍'), ['レバレッジは最大20倍']);
  assert.deepStrictEqual(figuresOver('레버리지는 최대 20배'), ['레버리지는 최대 20배']);
  assert.deepStrictEqual(figuresOver('leverage up to 10×'), [], 'the cap itself is not a hit');
  assert.deepStrictEqual(figuresOver('a 20x faster scan'), [], 'a figure that is not leverage');
});

test('the Arena engine caps leverage at 10x, and refuses 11x (both arms)', () => {
  const arena = require('../lib/arena');
  assert.strictEqual(arena.MAX_LEVERAGE, LEVERAGE_CAP);
  const open = (leverage) => arena.validateOpen({ symbol: 'BTCUSDT', direction: 'LONG', margin: 100, leverage }, 10000, 0);
  assert.strictEqual(open(LEVERAGE_CAP).ok, true, 'the cap itself opens');
  assert.strictEqual(open(LEVERAGE_CAP + 1).code, 'leverage', 'one over the cap is refused');
  const { validateSeason } = require('../lib/arena_seasons');
  const season = (max_leverage) => validateSeason({ name: 'Cap check', starts_at: '2027-01-01', ends_at: '2027-01-15', rules: { max_leverage } });
  assert.strictEqual(season(LEVERAGE_CAP).ok, true, 'a season may cap at the cap');
  assert.strictEqual(season(LEVERAGE_CAP + 1).ok, false, 'a season may not offer more than the engine');
});

test('every leverage control on the Arena page tops out at the cap', () => {
  const html = read(path.join(PUBLIC, 'arena.html'));
  const inputs = [...html.matchAll(/<input id="(\w*Lev)"[^>]*>/g)];
  assert.deepStrictEqual(inputs.map((m) => m[1]).sort(), ['fLev', 'sLev', 'sbLev', 'ssLev', 'tLev'], 'the five controls');
  for (const [tag, id] of inputs) {
    const max = tag.match(/\bmax="(\d+)"/);
    assert.ok(max, `${id} has no max`);
    assert.strictEqual(Number(max[1]), LEVERAGE_CAP, `${id} offers ${max[1]}x`);
  }
});

test('no copy, in any language, offers leverage above the cap', () => {
  const { STRINGS } = require('../public/js/i18n.js');
  const dict = [];
  for (const [key, byLang] of Object.entries(STRINGS)) {
    for (const [lang, text] of Object.entries(byLang)) {
      if (typeof text === 'string' && figuresOver(text).length) dict.push(`${key} [${lang}]: ${figuresOver(text).join(' | ')}`);
    }
  }
  assert.deepStrictEqual(dict, [], 'dictionary strings offer leverage above the cap');
  const hits = [];
  const excused = new Set();
  for (const src of SOURCES) {
    for (const piece of src.copy || []) {
      if (!figuresOver(piece.text).length) continue;
      if (LEVERAGE_EXCEPTIONS[src.file]) { excused.add(src.file); continue; }
      hits.push(`${src.file}:${piece.line}: ${figuresOver(piece.text).join(' | ')}`);
    }
  }
  assert.deepStrictEqual(hits, [], 'public copy offers leverage above the cap');
  assertExceptionsAreLive(LEVERAGE_EXCEPTIONS, excused, 'the leverage cap rule');
  // The landing page's Arena card prints the engine's own figure.
  const index = read(path.join(PUBLIC, 'index.html'));
  assert.match(index, new RegExp(`data-rc-arena-lev>${LEVERAGE_CAP}<`));
});

// ── Rule 6: paper for everyone, live for admins only (since 8 December 2026) ─

/**
 * The owner's sentence. Since 8 December 2026 a confirm by anyone who is not
 * an operator is a paper fill whatever keys they link (LIVE_ADMIN_ONLY, on by
 * default). Copy that offered a member live trading "on your own exchange
 * keys" promised what the bot refuses.
 */
const ADMIN_ONLY = 'Paper trading for everyone. Live trading is admin-only.';
/**
 * Copy that offers live trading on a member's own keys, tells them to go live,
 * or says a step of theirs unlocks live trading or an exchange connection
 * ("optional — unlocks live trading" sat on the dashboard's Telegram panel).
 */
const OWN_KEYS_LIVE = /\blive\b[^.;!?]{0,80}\bown\b[^.;!?]{0,40}\bkeys?\b|\bown\b[^.;!?]{0,40}\bkeys?\b[^.;!?]{0,80}\blive\b|\bvenue you connect\b|\bgo(?:ing)? live\b|\bunlocks?\b[^.;!?]{0,40}\b(?:live|exchange)\b|\bconnect (?:an|your) exchange to\b|\bturns it on for your account\b|\bpaper or live\b[^.;!?]{0,20}\byour choice\b/i;
/** Each excused piece of copy: its file, a phrase it holds, and why. Two-way, like the lists above. */
const LIVE_EXCEPTIONS = [
  { file: 'app/public/js/dashboard.js', has: 'Go live',
    why: 'the checklist\'s live step, which the dashboard shows only to an admin (`approved`, the plan /me '
      + 'reads from the database); every other member\'s ladder ends at Telegram.' },
  { file: 'app/public/js/dashboard.js', has: 'Live-on-your-own-keys checklist',
    why: 'the Account view\'s readout of the bot\'s per-user live gate (/api/authority live_checklist): it '
      + 'reports each precondition the bot checks, and offers nothing.' },
  { file: 'app/public/js/dashboard.js', has: 'before any live trade on your own keys',
    why: 'the custody badge of that same readout: what the bot\'s per-user gate requires, not an offer of it.' },
  { file: 'app/public/js/dashboard.js', has: 'unlock exchange connections',
    why: 'the checklist\'s Telegram hint for an admin, whose next step (connect an exchange) needs '
      + 'Telegram first; every other member reads dd.chk_tg_h_paper, which offers alerts and chat only.' },
  { file: 'app/content/docs/getting-started.md', has: 'live',
    why: 'the guide to running your own copy of the bot: its operator goes live on their own install.' },
  { file: 'app/content/docs/live-trading.md', has: 'live',
    why: 'the operator\'s guide to the live flags of a copy they run themselves (PER_USER_LIVE_ENABLED and the rest).' },
  { file: 'app/content/docs/security-permissions.md', has: 'live',
    why: 'the key-permission table for running your own copy: which exchange permissions a self-hosted live bot needs.' },
  { file: 'app/content/site/terms/index.html', has: 'own API keys',
    why: 'the terms of service, written once in site/ and served byte for byte (routes/legal.js); its live clause '
      + 'is conditional ("where the product offers live trading") and its wording is the owner\'s.' },
];
const DICT_LIVE_EXCEPTIONS = {
  'dd.chk_live_l': 'the checklist\'s "Go live" step label, shown only to an admin.',
  'dd.chk_tg_h': 'the checklist\'s Telegram hint for an admin only (exchange connections need Telegram first); '
    + 'every other member reads dd.chk_tg_h_paper.',
};
/** The dictionary keys that carry the owner's sentence, and where in each it sits. */
const ADMIN_ONLY_KEYS = {
  'lp.venues_connect': 'is', 'dd.live_admin_only': 'is', 'hero.body': 'ends', 'doors.d3_p': 'ends',
  'auth.verify_why': 'ends', 'acc.linked_ok': 'ends', 'dd.tg_linked': 'ends', 'lp.how_3p': 'starts',
  'acc.link_tg_body': 'has', 'dd.tg_intro': 'ends', 'ctl.paper_stops': 'ends', 'lp.w2_p': 'ends',
};

test('the own-keys pattern matches the lines it replaced, and not the sentence that replaced them', () => {
  for (const t of ['Paper-trade free in your browser; go live only on your own exchange keys.',
    'Bring your own withdrawal-disabled keys on any one of them — your live account trades on the venue you connect',
    'Live trades run on your own exchange keys, never ours.', 'Go live to place real exchange stops.',
    'optional — unlocks live trading', 'Sign in and connect an exchange to unlock live scans and your own portfolio.',
    'Paper by default; live only when the operator turns it on for your account.', 'paper or live — your choice']) {
    assert.ok(OWN_KEYS_LIVE.test(t), t);
  }
  for (const t of [ADMIN_ONLY, 'We never ask for your keys.', 'no exchange keys, no setup', 'live market prices',
    'optional — trade alerts and chat', 'Get trade alerts and chat with the agent on Telegram.',
    'paper for everyone, live for admins']) {
    assert.ok(!OWN_KEYS_LIVE.test(t), t);
  }
});

test('the dictionary offers no member live trading on their own keys', () => {
  const { STRINGS } = require('../public/js/i18n.js');
  const hits = [];
  const excused = new Set();
  for (const [key, byLang] of Object.entries(STRINGS)) {
    if (typeof byLang.en !== 'string' || !OWN_KEYS_LIVE.test(byLang.en)) continue;
    if (DICT_LIVE_EXCEPTIONS[key]) { excused.add(key); continue; }
    hits.push(`${key}: ${byLang.en.slice(0, 120)}`);
  }
  assert.deepStrictEqual(hits, [], 'dictionary strings offer a member live trading on their own keys');
  for (const key of Object.keys(DICT_LIVE_EXCEPTIONS)) assert.ok(excused.has(key), `${key} is excused but no longer says it`);
});

test('no page, script, server string or doc offers a member live trading on their own keys', () => {
  const hits = [];
  const used = new Set();
  for (const src of SOURCES) {
    for (const piece of src.copy || []) {
      if (!OWN_KEYS_LIVE.test(piece.text)) continue;
      const ex = LIVE_EXCEPTIONS.find((e) => e.file === src.file && piece.text.includes(e.has));
      if (ex) { used.add(ex); continue; }
      hits.push(`${src.file}:${piece.line}: ${piece.text.trim().slice(0, 140)}`);
    }
  }
  assert.deepStrictEqual(hits, [], `${hits.length} place(s) offer a member live trading on their own keys`);
  for (const ex of LIVE_EXCEPTIONS) {
    assert.ok(ex.why.length > 40, `${ex.file}: an exception needs a reason a reviewer can check`);
    assert.ok(used.has(ex), `${ex.file} ("${ex.has}") is excused but no longer says it: remove the exception`);
  }
});

test('the owner\'s sentence is in every key that replaced a live offer, translated once per language', () => {
  const { STRINGS, LANGS } = require('../public/js/i18n.js');
  const line = STRINGS['dd.live_admin_only'];
  assert.strictEqual(line.en, ADMIN_ONLY);
  for (const [key, where] of Object.entries(ADMIN_ONLY_KEYS)) {
    const en = STRINGS[key] && STRINGS[key].en;
    assert.ok(en, `${key} is missing`);
    const ok = { is: en === ADMIN_ONLY, ends: en.endsWith(ADMIN_ONLY), starts: en.startsWith(ADMIN_ONLY), has: en.includes(ADMIN_ONLY) }[where];
    assert.ok(ok, `${key} does not carry the sentence (${where}): ${en}`);
    for (const l of LANGS) {
      const t = STRINGS[key][l.code];
      assert.ok(t && line[l.code], `${key} has no ${l.code}`);
      // One sentence, translated once: each language's own version of it appears in every key.
      assert.ok(t.includes(line[l.code]), `${key} [${l.code}] says it differently: ${t}`);
    }
  }
});

test('the landing page says the sentence before the dictionary loads', () => {
  // Since the 9 Dec 2026 homepage the venue note is on /explore, the doors are
  // gone, and the account card's linking lines are the dashboard's own
  // (dd.tg_linked, checked below). The homepage's new admin-only lines join.
  const { STRINGS } = require('../public/js/i18n.js');
  const PAGES = {
    'index.html': ['hero.body', 'lp.how_3p', 'auth.verify_why', 'con.cannot4', 'faq.a3', 'home.shot_cap'],
    'explore.html': ['lp.venues_connect'],
  };
  for (const [file, keys] of Object.entries(PAGES)) {
    const page = read(path.join(PUBLIC, file));
    for (const key of keys) {
      const m = page.match(new RegExp(`data-i18n="${key.replace(/\./g, '\\.')}"[^>]*>([^<]*)<`));
      assert.ok(m, `${key} is not on ${file}`);
      assert.strictEqual(decode(m[1]), STRINGS[key].en, `${key}: ${file}'s own English drifted from the dictionary's`);
      assert.match(m[1], /Live trading is admin-only\./, `${key} on ${file} no longer says live trading is admin-only`);
    }
  }
  // The dashboard paints its Telegram line from a fallback before the
  // dictionary loads; the fallback is the dictionary's English.
  const dash = read(path.join(PUBLIC, 'js', 'dashboard.js'));
  const f = dash.match(/T\('dd\.tg_linked', '([^']*)'\)/);
  assert.ok(f, 'the dashboard no longer says Telegram is linked');
  assert.strictEqual(f[1], STRINGS['dd.tg_linked'].en);
});

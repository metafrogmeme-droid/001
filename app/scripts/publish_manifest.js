#!/usr/bin/env node
'use strict';
/**
 * What a web publish ships, and every place the website reads outside it.
 *
 *   node app/scripts/publish_manifest.js --list      # the paths a publish ships
 *   node app/scripts/publish_manifest.js --check     # the manifest against the code
 *   node app/scripts/publish_manifest.js --present   # is each shipped path beside this app/?
 *   node app/scripts/publish_manifest.js --present /path/to/publish/root
 *
 * THE FINDING. The web publish copied `app/` and nothing beside it.
 * `app/lib/signal_registry.js` reads `../../config/signal_sources.json`, so
 * on the live host every read of the registry was ENOENT
 * ("[signal_prefs] read: Error") until the file was copied there by hand.
 * `app/lib/cover_page.js` requires `../../contracts/cover/flags.cjs` when
 * server.js loads it, so a publish root holding `app/` alone does not start.
 * Nothing said what a publish has to carry.
 *
 * THE MANIFEST is `app/publish_manifest.json`. It has two lists:
 *
 *   ships        the paths a publish copies, each to the same path under the
 *                publish root. `app/` is first; the rest are single files
 *                outside it that the website reads at run time.
 *   not_shipped  every other place a file under `app/` builds a path outside
 *                `app/`, with the reason it is not shipped: the bot's state
 *                directory, a subprocess that needs the bot's checkout, a
 *                reader whose file is published another way, a script run
 *                from a full checkout.
 *
 * Both lists are held to the code in both directions (`problems`): a path
 * built outside `app/` that neither list names fails, a `not_shipped` row the
 * code no longer has fails, and a shipped file nothing reads fails.
 *
 * WHAT THE SCAN READS (`scan`): in every .js, .cjs and .mjs under `app/`
 * except node_modules, test, public and content, with comments blanked,
 *
 *   - `<anything>.join(__dirname, ...)` and `.resolve(__dirname, ...)`, by
 *     their leading string-literal arguments;
 *   - a constant bound to one of those, wherever the file then uses it:
 *     `path.join(ROOT, 'config', 'x.json')` is `config/x.json`, and any other
 *     use (`cwd: ROOT`, an export) is the directory itself;
 *   - such a constant imported from another file under `app/` by
 *     `const { NAME } = require('./x')`;
 *   - `require('../../x')` and `require.resolve('../../x')`.
 *
 * A file's own location used any other way (`__dirname` in a template or a
 * concatenation, `__filename`, `import.meta`) is a shape the scan does not
 * read, and `problems` reports it instead of passing over it
 * (`unreadShapes`): write the path as `path.join(__dirname, ...)`.
 *
 * WHAT IT CANNOT READ: a path joined onto `process.cwd()` or an environment
 * variable, a path passed through a function, a `..` segment held in a
 * variable. It reads shapes, not reachability. The publish tree is also
 * driven: app/test/the_publish_manifest_ships_what_the_website_reads.test.js
 * copies what the manifest ships to an empty directory and loads every module
 * of the website there.
 */

const fs = require('node:fs');
const path = require('node:path');

const APP = path.join(__dirname, '..');
const REPO = path.join(APP, '..');
const MANIFEST_FILE = path.join(APP, 'publish_manifest.json');
const SCHEMA_VERSION = 1;
// Not the server's code: dependencies, the suite, browser files, served copies.
const NOT_SCANNED = ['node_modules', 'test', 'public', 'content'];
const SOURCE = /\.(?:js|cjs|mjs)$/;
const WHY_MIN = 20;
// Never published: secrets, and state a process writes while it runs.
const NEVER_SHIPPED = [
  /(^|\/)\.env(\.|$)/, /(^|\/)web\.env$/, /\.(pem|key|p12|pfx)$/i, /secret|credential|password/i,
  /^data(\/|$)/, /^logs(\/|$)/, /(^|\/)\.git(\/|$)/, /(^|\/)node_modules(\/|$)/,
];

class ManifestError extends Error {
  constructor(message) {
    super(message);
    this.name = 'ManifestError';
  }
}

function plain(v) {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

function sameKeys(obj, keys) {
  const got = Object.keys(obj).sort();
  return got.length === keys.length && got.every((k, i) => k === keys[i]);
}

/** A repo-relative path, forward slashes, no `.` or `..` segment, not absolute. */
function cleanPath(p) {
  if (typeof p !== 'string' || !p || p.startsWith('/') || p.includes('\\')) return false;
  const parts = p.replace(/\/$/, '').split('/');
  return parts.every((s) => s && s !== '.' && s !== '..');
}

/** The manifest in `doc`, checked. Throws ManifestError. */
function parse(doc) {
  if (!plain(doc) || !sameKeys(doc, ['about', 'not_shipped', 'schema_version', 'ships'])) {
    throw new ManifestError('the manifest is an object of schema_version, about, ships and not_shipped');
  }
  if (doc.schema_version !== SCHEMA_VERSION) throw new ManifestError('unknown schema_version');
  if (typeof doc.about !== 'string' || !doc.about.trim()) throw new ManifestError('about is a sentence');
  if (!Array.isArray(doc.ships) || !doc.ships.length) throw new ManifestError('ships is a non-empty list');
  if (!Array.isArray(doc.not_shipped)) throw new ManifestError('not_shipped is a list');
  const seen = new Set();
  const ships = doc.ships.map((row, i) => {
    if (!plain(row) || !sameKeys(row, ['path', 'why'])) throw new ManifestError('a shipped row has exactly path and why');
    if (!cleanPath(row.path)) throw new ManifestError('a shipped path is relative to the repository, with no .. segment');
    if (typeof row.why !== 'string' || row.why.trim().length < WHY_MIN) throw new ManifestError('a shipped row says why');
    if (i === 0 && row.path !== 'app/') throw new ManifestError('the first shipped path is app/');
    if (i > 0 && (row.path === 'app' || row.path.startsWith('app/'))) throw new ManifestError('app/ is shipped once, whole');
    if (i > 0 && row.path.endsWith('/')) throw new ManifestError('outside app/, a publish ships single files, not folders');
    if (NEVER_SHIPPED.some((re) => re.test(row.path))) throw new ManifestError('a secret or a state file is never published');
    if (seen.has(row.path)) throw new ManifestError('a shipped path is listed once');
    seen.add(row.path);
    return Object.freeze({ path: row.path, why: row.why });
  });
  const pairs = new Set();
  const notShipped = doc.not_shipped.map((row) => {
    if (!plain(row) || !sameKeys(row, ['file', 'reads', 'why'])) {
      throw new ManifestError('a not_shipped row has exactly file, reads and why');
    }
    if (!cleanPath(row.file) || !row.file.startsWith('app/')) throw new ManifestError('file is a path under app/');
    if (row.reads !== '.' && !cleanPath(row.reads)) throw new ManifestError('reads is a path relative to the repository, or "."');
    if (typeof row.why !== 'string' || row.why.trim().length < WHY_MIN) throw new ManifestError('a not_shipped row says why');
    const key = `${row.file}\t${row.reads}`;
    if (pairs.has(key)) throw new ManifestError('a not_shipped row is listed once');
    pairs.add(key);
    return Object.freeze({ file: row.file, reads: row.reads, why: row.why });
  });
  return Object.freeze({ about: doc.about, ships: Object.freeze(ships), not_shipped: Object.freeze(notShipped) });
}

/** The committed manifest. Throws when it cannot be read or parsed. */
function load(file = MANIFEST_FILE) {
  return parse(JSON.parse(fs.readFileSync(file, 'utf8')));
}

// ── the scan ────────────────────────────────────────────────────────────────

// Lazy: test/ is not published, and --list and --present must run without it.
function codeOnly(src) {
  return require('../test/helpers/code_only').codeOnly(src);
}

function posix(p) {
  return p.split(path.sep).join('/');
}

const LITERAL = /^\s*(?:'([^'\\\n]*)'|"([^"\\\n]*)")\s*(,|\))/;

/** The string-literal arguments at `code[i]`, and whether a non-literal one follows them. */
function literalArgs(code, i) {
  const segs = [];
  let rest = code.slice(i);
  for (;;) {
    const m = LITERAL.exec(rest);
    if (!m) return { segs, more: !/^\s*\)/.test(rest) };
    segs.push(m[1] !== undefined ? m[1] : m[2]);
    if (m[3] === ')') return { segs, more: false };
    rest = rest.slice(m[0].length);
  }
}

const NAME = '[A-Za-z_$][\\w$]*';
// The token is assembled, so that this file's own source does not hold it in
// a string the scan would then have to read as a use.
const DIR = ['__dir', 'name'].join('');
const FILE = ['__file', 'name'].join('');
// Any object's .join/.resolve: `path`, `require('path')`, an alias.
const PATH_OBJECT = `(?:[\\w$]+|require\\(\\s*['"][^'"\\n]*['"]\\s*\\))`;
const DIRNAME_JOIN = new RegExp(`(?:\\b(?:const|let|var)\\s+(${NAME})\\s*=\\s*${PATH_OBJECT})?\\.(?:join|resolve)\\(\\s*${DIR}\\s*,`, 'g');
const OWN_LOCATION = new RegExp(`(?<![\\w$.])(?:${DIR}|${FILE})(?![\\w$])|\\bimport\\.meta\\b`, 'g');
const REQUIRE = /\brequire(?:\.resolve)?\(\s*(?:'([^'\n]+)'|"([^"\n]+)")\s*\)/g;
const DESTRUCTURED = new RegExp(`\\b(?:const|let|var)\\s*\\{([^}]*)\\}\\s*=\\s*require\\(\\s*(?:'([^'\\n]+)'|"([^"\\n]+)")\\s*\\)`, 'g');

/**
 * One file's reading.
 *
 *   rel       its path relative to the repository
 *   src       its source
 *   imported  Map(name -> absolute directory) of outside-app constants this
 *             file takes from another by `const { NAME } = require(...)`
 *
 * Returns { reads: [repo-relative path or '.'], bases: Map(name -> absolute),
 * unread }. `bases` are the constants this file binds to a path outside
 * app/. `unread` counts the uses of the file's own location that are not the
 * first argument of a .join or .resolve: shapes this scan does not follow.
 */
function scanSource(rel, src, { repo = REPO, imported = new Map() } = {}) {
  const app = path.join(repo, 'app');
  const dir = path.dirname(path.join(repo, rel));
  const code = codeOnly(src);
  const outside = (p) => path.relative(app, p).split(path.sep)[0] === '..';
  const name = (p) => posix(path.relative(repo, p)) || '.';
  const reads = new Set();
  const bases = new Map();

  let joined = 0;
  for (const m of code.matchAll(DIRNAME_JOIN)) {
    joined += 1;
    const { segs, more } = literalArgs(code, m.index + m[0].length);
    const target = path.resolve(dir, ...segs);
    if (!outside(target)) continue;
    if (m[1] && !more) bases.set(m[1], target);
    else reads.add(name(target));
  }
  for (const m of code.matchAll(REQUIRE)) {
    const spec = m[1] || m[2];
    if (!spec.startsWith('.')) continue;
    const target = path.resolve(dir, spec);
    if (outside(target)) reads.add(name(target));
  }
  const known = new Map([...imported, ...bases]);
  // Where a name is taken from another file is not a use of it.
  const importSpans = [...code.matchAll(DESTRUCTURED)].map((m) => [m.index, m.index + m[0].length]);
  for (const [ident, base] of known) {
    const esc = ident.replace(/\$/g, '\\$');
    const use = new RegExp(`(\\.(?:join|resolve)\\(\\s*)?(?<![\\w$.])${esc}(?![\\w$])(\\s*,)?`, 'g');
    const declared = new RegExp(`\\b(?:const|let|var)\\s+$`);
    let uses = 0;
    for (const m of code.matchAll(use)) {
      if (bases.has(ident) && declared.test(code.slice(0, m.index))) continue;
      if (importSpans.some(([a, b]) => m.index >= a && m.index < b)) continue;
      uses += 1;
      if (m[1] && m[2]) {
        const { segs } = literalArgs(code, m.index + m[0].length);
        reads.add(name(path.resolve(base, ...segs)));
      } else {
        reads.add(name(base));
      }
    }
    // Bound and never used: still a path outside app/ somebody wrote down.
    if (!uses && bases.has(ident)) reads.add(name(base));
  }
  const unread = (code.match(OWN_LOCATION) || []).length - joined;
  return { reads: [...reads].sort(), bases, unread };
}

function sourceFiles(repo = REPO) {
  const app = path.join(repo, 'app');
  const out = [];
  (function walk(d) {
    for (const e of fs.readdirSync(d, { withFileTypes: true })) {
      const p = path.join(d, e.name);
      if (e.isDirectory()) {
        if (e.name === 'node_modules' || (d === app && NOT_SCANNED.includes(e.name))) continue;
        walk(p);
      } else if (SOURCE.test(e.name)) out.push(p);
    }
  }(app));
  return out.sort();
}

function resolveModule(dir, spec) {
  const base = path.resolve(dir, spec);
  for (const p of [base, `${base}.js`, `${base}.cjs`, path.join(base, 'index.js')]) {
    try { if (fs.statSync(p).isFile()) return p; } catch (e) { /* try the next spelling */ }
  }
  return null;
}

/** Every { file, reads } pair under app/, sorted. Two passes, for imported constants. */
function scan({ repo = REPO } = {}) {
  const files = sourceFiles(repo).map((abs) => ({ abs, rel: posix(path.relative(repo, abs)), src: fs.readFileSync(abs, 'utf8') }));
  const first = new Map(files.map((f) => [f.abs, scanSource(f.rel, f.src, { repo })]));
  const pairs = [];
  for (const f of files) {
    const imported = new Map();
    for (const m of codeOnly(f.src).matchAll(DESTRUCTURED)) {
      const spec = m[2] || m[3];
      if (!spec.startsWith('.')) continue;
      const from = first.get(resolveModule(path.dirname(f.abs), spec));
      if (!from) continue;
      for (const part of m[1].split(',')) {
        const [theirs, ours] = part.split(':').map((s) => s.trim());
        if (from.bases.has(theirs)) imported.set(ours || theirs, from.bases.get(theirs));
      }
    }
    const { reads } = imported.size ? scanSource(f.rel, f.src, { repo, imported }) : first.get(f.abs);
    for (const r of reads) pairs.push({ file: f.rel, reads: r });
  }
  return pairs;
}

/** Files that use their own location in a shape `scanSource` does not follow. */
function unreadShapes({ repo = REPO } = {}) {
  const out = [];
  for (const abs of sourceFiles(repo)) {
    const rel = posix(path.relative(repo, abs));
    const { unread } = scanSource(rel, fs.readFileSync(abs, 'utf8'), { repo });
    if (unread > 0) out.push({ file: rel, count: unread });
  }
  return out;
}

// ── the manifest against the code ───────────────────────────────────────────

/** Is `target` (a repo-relative path) carried by a publish of `ships`? */
function shipped(target, ships) {
  return ships.some(({ path: p }) => (p.endsWith('/') ? `${target}/`.startsWith(p) : target === p));
}

/** Relative requires of a shipped file outside app/: they must be shipped too. */
function unshippedRequires(manifest, repo = REPO) {
  const out = [];
  for (const { path: p } of manifest.ships.slice(1)) {
    if (!SOURCE.test(p)) continue;
    let src;
    try { src = fs.readFileSync(path.join(repo, p), 'utf8'); } catch (e) { continue; }
    for (const m of codeOnly(src).matchAll(REQUIRE)) {
      const spec = m[1] || m[2];
      if (!spec.startsWith('.')) continue;
      const abs = resolveModule(path.dirname(path.join(repo, p)), spec);
      const rel = abs ? posix(path.relative(repo, abs)) : posix(path.relative(repo, path.resolve(path.dirname(path.join(repo, p)), spec)));
      if (!shipped(rel, manifest.ships)) out.push(`${p} requires ${rel}, which the manifest does not ship`);
    }
  }
  return out;
}

/** Everything wrong between the manifest and the code; [] when they agree. */
function problems({ repo = REPO, manifest = load(), found = scan({ repo }), unread = unreadShapes({ repo }) } = {}) {
  const out = [];
  for (const u of unread) {
    out.push(`${u.file} uses its own location in a shape the scan does not read (${u.count}): `
      + `write the path as path.join(${DIR}, ...)`);
  }
  const key = (r) => `${r.file}\t${r.reads}`;
  const listed = new Map(manifest.not_shipped.map((r) => [key(r), r]));
  const seen = new Set(found.map(key));
  for (const r of found) {
    const isShipped = shipped(r.reads, manifest.ships);
    if (isShipped && listed.has(key(r))) out.push(`${r.file} reads ${r.reads}: shipped and listed under not_shipped`);
    if (!isShipped && !listed.has(key(r))) {
      out.push(`${r.file} reads ${r.reads}, outside app/: ship it (ships) or say why not (not_shipped)`);
    }
  }
  for (const r of manifest.not_shipped) {
    if (!seen.has(key(r))) out.push(`not_shipped lists ${r.file} reading ${r.reads}, which the code no longer does`);
  }
  for (const { path: p } of manifest.ships) {
    let st = null;
    try { st = fs.statSync(path.join(repo, p)); } catch (e) { st = null; }
    if (!st || (p.endsWith('/') ? !st.isDirectory() : !st.isFile())) {
      out.push(`ships lists ${p}, which is not in the repository`);
    }
  }
  for (const { path: p } of manifest.ships.slice(1)) {
    if (!found.some((r) => r.reads === p)) out.push(`ships lists ${p}, which no file under app/ reads`);
  }
  return out.concat(unshippedRequires(manifest, repo));
}

/** The shipped paths missing under `root`; [] when a publish there is whole. */
function missingUnder(root, manifest = load()) {
  const out = [];
  for (const { path: p } of manifest.ships) {
    let st = null;
    try { st = fs.statSync(path.join(root, p)); } catch (e) { st = null; }
    if (!st || (p.endsWith('/') ? !st.isDirectory() : !st.isFile())) out.push(p);
  }
  return out;
}

// Exit codes, as scripts/verify_deploy.sh uses them: 0 holds, 1 does not,
// 2 a usage error, 3 could not be checked. 2 and 3 checked nothing.
function main(argv) {
  const [mode, arg, ...extra] = argv;
  if (extra.length || !['--list', '--check', '--present'].includes(mode) || (arg !== undefined && mode !== '--present')) {
    console.error('usage: publish_manifest.js --list | --check | --present [publish root]');
    return 2;
  }
  let manifest;
  try {
    manifest = load();
  } catch (err) {
    console.error(`COULD NOT CHECK: app/publish_manifest.json could not be read (${err && err.name ? err.name : 'Error'})`);
    return 3;
  }
  if (mode === '--list') {
    for (const { path: p } of manifest.ships) console.log(p);
    return 0;
  }
  if (mode === '--present') {
    const root = path.resolve(arg || REPO);
    let isDir = false;
    try { isDir = fs.statSync(root).isDirectory(); } catch (e) { isDir = false; }
    if (!isDir) {
      console.error('COULD NOT CHECK: the publish root is not a directory that can be read');
      return 3;
    }
    const missing = missingUnder(root, manifest);
    if (missing.length) {
      console.error('MISSING from the publish root (the manifest ships them):\n  ' + missing.join('\n  '));
      return 1;
    }
    console.log(`every path the manifest ships is present (${manifest.ships.length})`);
    return 0;
  }
  let found;
  try {
    found = problems({ manifest });
  } catch (err) {
    console.error(`COULD NOT CHECK: the scan failed (${err && err.name ? err.name : 'Error'})`);
    return 3;
  }
  if (found.length) {
    console.error('app/publish_manifest.json does not match the code:\n  ' + found.join('\n  '));
    return 1;
  }
  console.log('app/publish_manifest.json matches every path app/ reads outside itself');
  return 0;
}

if (require.main === module) process.exit(main(process.argv.slice(2)));

module.exports = {
  MANIFEST_FILE, REPO, NOT_SCANNED, ManifestError,
  parse, load, scanSource, scan, unreadShapes, shipped, problems, missingUnder, main,
};

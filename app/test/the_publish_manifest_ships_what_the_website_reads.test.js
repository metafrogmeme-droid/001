'use strict';
/**
 * A web publish ships what the website reads.
 *
 * The publish copied `app/` and nothing beside it. `lib/signal_registry.js`
 * reads `../../config/signal_sources.json`, so on the live host every read of
 * the registry was ENOENT ("[signal_prefs] read: Error") until somebody
 * copied the file there by hand. `lib/cover_page.js` requires
 * `../../contracts/cover/flags.cjs` when server.js loads it, so a publish
 * root holding `app/` alone does not start at all.
 *
 * `app/publish_manifest.json` is now the one list of what a publish ships,
 * and of every other place a file under `app/` builds a path outside `app/`
 * with the reason it is not shipped. `scripts/publish_manifest.js` reads it.
 *
 * Two kinds of test, because a scan cannot see reachability and a drive
 * cannot see a read nobody triggered:
 *
 *   THE SCAN. Every path built outside `app/` is in `ships` or `not_shipped`,
 *   and both lists are held the other way too: a `not_shipped` row the code
 *   no longer has is stale, and a shipped file nothing reads is stale. The
 *   scanner is first shown that it reads what it claims, on written cases.
 *
 *   THE DRIVE. What the manifest ships is copied to an empty directory and
 *   every module under lib/ and routes/ is loaded there in its own process,
 *   then the signal registry is read. With the manifest it all loads; with
 *   `app/` alone, or with either shipped file left out, it fails the way the
 *   live host did.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const M = require('../scripts/publish_manifest');

const APP = path.join(__dirname, '..');
const REPO = path.join(APP, '..');
const CLI = path.join(APP, 'scripts', 'publish_manifest.js');
const LOADER = path.join(__dirname, 'helpers', 'load_staged_app.js');

const manifest = M.load();
const found = M.scan();
const SHIPPED_FILES = manifest.ships.slice(1).map((r) => r.path);

// ── the scanner reads what it claims ────────────────────────────────────────

function reads(rel, src, opts) {
  return M.scanSource(rel, src, Object.assign({ repo: REPO }, opts)).reads;
}

test('the scanner reads a path built from __dirname, and only when it leaves app/', () => {
  const at = 'app/lib/x.js';
  assert.deepEqual(reads(at, "const F = path.join(__dirname, '..', '..', 'config', 'a.json'); fs.readFileSync(F);"), ['config/a.json']);
  assert.deepEqual(reads(at, "fs.readFileSync(path.join(__dirname, '..', '..', 'config', 'a.json'));"), ['config/a.json']);
  assert.deepEqual(reads(at, "fs.readFileSync(path.resolve(__dirname, '../../token/config/r.json'));"), ['token/config/r.json']);
  assert.deepEqual(reads(at, 'const F = path.join(__dirname, "..", "..", "docs", "learn");'), ['docs/learn']);
  // One directory deeper needs one more `..`.
  assert.deepEqual(reads('app/lib/xnav/y.js', "const F = path.join(__dirname, '..', '..', '..', 'bot', 'p.json');"), ['bot/p.json']);
  assert.deepEqual(reads('app/lib/xnav/y.js', "const F = path.join(__dirname, '..', '..', 'content', 'p.json');"), []);
  // Inside app/: not a finding.
  assert.deepEqual(reads(at, "const F = path.join(__dirname, '..', 'content', 'a.json');"), []);
  assert.deepEqual(reads(at, "const F = path.join(__dirname, 'sibling.js');"), []);
  // A path that leaves and comes back is inside.
  assert.deepEqual(reads(at, "const F = path.join(__dirname, '..', '..', 'app', 'content', 'a.json');"), []);
});

test('the scanner follows a constant bound to a directory outside app/', () => {
  const at = 'app/routes/x.js';
  const head = "const ROOT = path.join(__dirname, '..', '..');\n";
  assert.deepEqual(reads(at, head + "const C = path.join(ROOT, 'contracts', 'cgc', 'chains.json');"), ['contracts/cgc/chains.json']);
  // Any other use is the directory itself: a working directory, an export.
  assert.deepEqual(reads(at, head + "spawn('python3', ['-m', 'bot.x'], { cwd: ROOT });"), ['.']);
  assert.deepEqual(reads(at, head + 'module.exports = { ROOT };'), ['.']);
  // A non-literal argument: the literal part is what can be named.
  assert.deepEqual(reads(at, head + "const p = path.join(ROOT, 'data', name);"), ['data']);
  assert.deepEqual(reads(at, head + 'const p = path.join(ROOT, name);'), ['.']);
  // Both uses are reported, not the first.
  assert.deepEqual(reads(at, head + "path.join(ROOT, 'config', 'a.json'); path.join(ROOT, 'token', 'b.json');"), ['config/a.json', 'token/b.json']);
  // Bound and never used is still a path somebody wrote down.
  assert.deepEqual(reads(at, head), ['.']);
  // Another name that merely contains this one is not a use of it.
  assert.deepEqual(reads(at, head + "path.join(ROOT, 'config', 'a.json'); const REPO_ROOT_X = 1; obj.ROOT;"), ['config/a.json']);
});

test('the scanner reads a require that leaves app/, and a constant taken from another file', () => {
  const at = 'app/lib/x.js';
  assert.deepEqual(reads(at, "const flags = require('../../contracts/cover/flags.cjs');"), ['contracts/cover/flags.cjs']);
  assert.deepEqual(reads(at, "return require.resolve('../../config/a.json');"), ['config/a.json']);
  assert.deepEqual(reads(at, "const a = require('./sibling'); const b = require('../auth'); const c = require('express');"), []);
  const imported = new Map([['REPO_ROOT', REPO]]);
  const src = "const { REPO_ROOT, other } = require('./state_dir');\nconst d = path.join(REPO_ROOT, 'data');";
  // The import line is where the name comes from, not a use of it.
  assert.deepEqual(reads(at, src, { imported }), ['data']);
  assert.deepEqual(reads(at, src), []);
});

test('the scanner reads any object\'s join, and reports a shape it cannot follow instead of passing it', () => {
  const at = 'app/routes/x.js';
  // The path module under another name is the same call.
  assert.deepEqual(reads(at, "const R = require('path').join(__dirname, '..', '..', 'config', 'risk_manifest.yaml');"), ['config/risk_manifest.yaml']);
  assert.deepEqual(reads(at, "const R = nodePath.resolve(__dirname, '..', '..', 'config', 'a.json'); use(R);"), ['config/a.json']);
  assert.deepEqual(reads(at, "use(p.join(__dirname, '..', '..', 'docs', 'learn'));"), ['docs/learn']);
  // What is bound is the path, not whatever was read from it.
  const parsed = "const doc = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', 'config', 'a.json'))); use(doc);";
  assert.deepEqual(reads(at, parsed), ['config/a.json']);

  const unread = (src) => M.scanSource(at, src, { repo: REPO }).unread;
  assert.equal(unread("const F = path.join(__dirname, '..', '..', 'config', 'a.json');"), 0);
  assert.equal(unread("const a = path.join(__dirname, 'x'); const b = path.resolve(__dirname, '..', 'y');"), 0);
  assert.equal(unread('const F = `${__dirname}/../../config/a.json`;'), 1);
  assert.equal(unread("const F = __dirname + '/../../config/a.json';"), 1);
  assert.equal(unread("const F = path.join(path.dirname(__dirname), '..', 'config');"), 1);
  assert.equal(unread("const F = path.join(base, __dirname);"), 1);
  assert.equal(unread("const F = path.dirname(__filename);"), 1);
  assert.equal(unread("const F = new URL('../../config/a.json', import.meta.url);"), 1);
  assert.equal(unread("// __dirname + '/../..'\nconst x = obj.__dirname;"), 0);

  // No scanned file uses one today, and one that did would fail the gate.
  assert.deepEqual(M.unreadShapes(), []);
  assert.deepEqual(M.problems({ manifest, found, unread: [{ file: 'app/routes/x.js', count: 2 }] }), [
    'app/routes/x.js uses its own location in a shape the scan does not read (2): write the path as path.join(__dirname, ...)',
  ]);
});

test('a whole tree is walked: imported constants are followed, unread shapes are counted, the suite is skipped', () => {
  const repo = fs.mkdtempSync(path.join(os.tmpdir(), 'scan-tree-'));
  try {
    const put = (rel, src) => {
      fs.mkdirSync(path.dirname(path.join(repo, rel)), { recursive: true });
      fs.writeFileSync(path.join(repo, rel), src);
    };
    put('app/lib/root.js', "const path = require('path');\nconst ROOT = path.join(__dirname, '..', '..');\nmodule.exports = { ROOT };\n");
    put('app/lib/book.js', "const path = require('path');\nconst { ROOT: R } = require('./root');\nconst d = path.join(R, 'data', 'book');\n");
    put('app/lib/inside.js', "const path = require('path');\nconst c = path.join(__dirname, '..', 'content', 'a.json');\n");
    put('app/routes/odd.js', 'const f = `${__dirname}/../../config/a.json`;\n');
    // Not the server's code: none of these is read.
    put('app/test/t.test.js', "const x = require('../../config/a.json'); const y = __dirname + '/..';\n");
    put('app/public/js/p.js', "const y = __dirname + '/../..';\n");
    put('app/node_modules/dep/index.js', "const z = require('../../../config/a.json');\n");
    put('app/lib/node_modules/dep/index.js', "const z = __filename;\n");
    assert.deepEqual(M.scan({ repo }), [
      { file: 'app/lib/book.js', reads: 'data/book' },
      { file: 'app/lib/root.js', reads: '.' },
    ]);
    assert.deepEqual(M.unreadShapes({ repo }), [{ file: 'app/routes/odd.js', count: 1 }]);
  } finally {
    fs.rmSync(repo, { recursive: true, force: true });
  }
});

test('the scanner does not read a comment or a docstring that quotes a path', () => {
  const at = 'app/lib/x.js';
  const src = [
    "// const F = path.join(__dirname, '..', '..', 'config', 'a.json');",
    "/* require('../../contracts/cover/flags.cjs') */",
    "/** reading `../../token/config/` answered 503 */",
    "const inside = path.join(__dirname, 'y.js');",
  ].join('\n');
  assert.deepEqual(reads(at, src), []);
});

test('the scan finds the sites read by hand, and is not empty', () => {
  const has = (file, target) => found.some((r) => r.file === file && r.reads === target);
  // path.join(__dirname, ...) bound to a constant
  assert.ok(has('app/lib/signal_registry.js', 'config/signal_sources.json'));
  assert.ok(has('app/lib/cgc_reading.js', 'contracts/cgc/chains.json'));
  // require(), at module load and inside a function
  assert.ok(has('app/lib/cover_page.js', 'contracts/cover/flags.cjs'));
  assert.ok(has('app/lib/admin_preview.js', 'contracts/cover/flags.cjs'));
  // one directory deeper
  assert.ok(has('app/lib/xnav/config.js', 'bot/xnav/placeholders.json'));
  // through a root constant
  assert.ok(has('app/lib/botcheck.js', 'bot/botcheck/catalog.json'));
  assert.ok(has('app/lib/env_file.js', '.env'));
  assert.ok(has('app/routes/panic.js', '.'));
  // a constant imported from lib/state_dir.js
  assert.ok(has('app/lib/quarantine_book.js', 'data'));
  // returned straight from a function
  assert.ok(has('app/routes/limit_scanner_shadow.js', 'benchmark/prereg/limit_scanner_forward_summary.json'));
  assert.ok(found.length >= 30, `the scan shrank to ${found.length} sites`);
  // Not scanned: dependencies, the suite, browser files, served copies.
  for (const r of found) {
    assert.ok(!M.NOT_SCANNED.some((d) => r.file.startsWith(`app/${d}/`)), r.file);
  }
});

// ── the manifest, and both directions ───────────────────────────────────────

test('the manifest ships app/ and the files the website reads beside it', () => {
  assert.equal(manifest.ships[0].path, 'app/');
  assert.deepEqual(SHIPPED_FILES, ['config/signal_sources.json', 'contracts/cover/flags.cjs']);
  assert.ok(M.shipped('app/lib/x.js', manifest.ships));
  assert.ok(M.shipped('config/signal_sources.json', manifest.ships));
  assert.ok(!M.shipped('config/risk_manifest.yaml', manifest.ships));
  assert.ok(!M.shipped('config', manifest.ships));
  assert.ok(!M.shipped('application/x.js', manifest.ships));
});

test('every path app/ builds outside itself is shipped or named with a reason, and nothing listed is stale', () => {
  // The whole gate, as `--check` runs it: its own scan, its own reading of the manifest.
  assert.deepEqual(M.problems(), []);
});

function without(list, pred) {
  return list.filter((r) => !pred(r));
}

test('a path the manifest does not name fails, in each list', () => {
  // The defect itself: the registry read with nothing shipping it.
  const noConfig = Object.assign({}, manifest, { ships: without(manifest.ships, (r) => r.path === 'config/signal_sources.json') });
  assert.deepEqual(M.problems({ manifest: noConfig, found, unread: [] }), [
    'app/lib/signal_registry.js reads config/signal_sources.json, outside app/: ship it (ships) or say why not (not_shipped)',
  ]);
  const noFlags = Object.assign({}, manifest, { ships: without(manifest.ships, (r) => r.path === 'contracts/cover/flags.cjs') });
  assert.deepEqual(M.problems({ manifest: noFlags, found, unread: [] }).length, 2); // both readers of the flags
  // A reason removed.
  const row = manifest.not_shipped.find((r) => r.file === 'app/lib/cgc_reading.js');
  const noReason = Object.assign({}, manifest, { not_shipped: without(manifest.not_shipped, (r) => r === row) });
  assert.deepEqual(M.problems({ manifest: noReason, found, unread: [] }), [
    'app/lib/cgc_reading.js reads contracts/cgc/chains.json, outside app/: ship it (ships) or say why not (not_shipped)',
  ]);
  // A new reader nobody listed.
  const more = found.concat([{ file: 'app/routes/new.js', reads: 'token/config/rclaw.mainnet.json' }]);
  assert.deepEqual(M.problems({ manifest, found: more, unread: [] }), [
    'app/routes/new.js reads token/config/rclaw.mainnet.json, outside app/: ship it (ships) or say why not (not_shipped)',
  ]);
});

test('a row the code no longer has fails, in each list', () => {
  const why = 'a reason long enough to be read as one';
  const stale = Object.assign({}, manifest, {
    not_shipped: manifest.not_shipped.concat([{ file: 'app/lib/gone.js', reads: 'docs/learn', why }]),
  });
  assert.deepEqual(M.problems({ manifest: stale, found, unread: [] }), [
    'not_shipped lists app/lib/gone.js reading docs/learn, which the code no longer does',
  ]);
  const unreadFile = Object.assign({}, manifest, {
    ships: manifest.ships.concat([{ path: 'config/mixer_addresses.json', why }]),
  });
  assert.deepEqual(M.problems({ manifest: unreadFile, found, unread: [] }), [
    'ships lists config/mixer_addresses.json, which no file under app/ reads',
  ]);
  const absent = Object.assign({}, manifest, {
    ships: manifest.ships.concat([{ path: 'config/not_a_file.json', why }]),
  });
  assert.ok(M.problems({ manifest: absent, found, unread: [] }).includes('ships lists config/not_a_file.json, which is not in the repository'));
  // Shipped and excused at once is two answers.
  const both = Object.assign({}, manifest, {
    not_shipped: manifest.not_shipped.concat([{ file: 'app/lib/signal_registry.js', reads: 'config/signal_sources.json', why }]),
  });
  assert.deepEqual(M.problems({ manifest: both, found, unread: [] }), [
    'app/lib/signal_registry.js reads config/signal_sources.json: shipped and listed under not_shipped',
  ]);
});

test('the manifest refuses a secret, a state directory, a folder beside app/ and a row with no reason', () => {
  const raw = JSON.parse(fs.readFileSync(M.MANIFEST_FILE, 'utf8'));
  assert.doesNotThrow(() => M.parse(raw));
  const why = 'a reason long enough to be read as one';
  const withShip = (row) => Object.assign({}, raw, { ships: raw.ships.concat([row]) });
  const refused = [
    withShip({ path: '.env', why }),
    withShip({ path: 'config/.env.production', why }),
    withShip({ path: 'web.env', why }),
    withShip({ path: 'data/users.json', why }),
    withShip({ path: 'logs/web.log', why }),
    withShip({ path: 'config/client_secret.json', why }),
    withShip({ path: 'token/keys/deployer.pem', why }),
    withShip({ path: 'config/', why }),
    withShip({ path: 'contracts/', why }),
    withShip({ path: '../outside.json', why }),
    withShip({ path: '/etc/passwd', why }),
    withShip({ path: 'config/../data/users.json', why }),
    withShip({ path: 'app/lib/x.js', why }),
    withShip({ path: 'config/signal_sources.json', why }),
    withShip({ path: 'config/rug_bytecode.json', why: 'short' }),
    withShip({ path: 'config/rug_bytecode.json' }),
    Object.assign({}, raw, { ships: raw.ships.slice(1) }),
    Object.assign({}, raw, { ships: [] }),
    Object.assign({}, raw, { schema_version: 2 }),
    Object.assign({}, raw, { not_shipped: raw.not_shipped.concat([{ file: 'bot/x.py', reads: 'data', why }]) }),
    Object.assign({}, raw, { not_shipped: raw.not_shipped.concat([{ file: 'app/lib/x.js', reads: 'data', why: '' }]) }),
    Object.assign({}, raw, { not_shipped: raw.not_shipped.concat([raw.not_shipped[0]]) }),
    Object.assign({}, raw, { extra: true }),
  ];
  for (const [i, doc] of refused.entries()) {
    assert.throws(() => M.parse(doc), { name: 'ManifestError' }, `case ${i}`);
  }
  // The other arm: an ordinary file beside app/ is accepted.
  assert.doesNotThrow(() => M.parse(withShip({ path: 'config/rug_bytecode.json', why })));
});

// ── the drive: a publish root that holds only what the manifest ships ───────

/** Copy app/ (dependencies linked, the suite left out) and `files` into a new directory. */
function stage(files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'publish-root-'));
  fs.cpSync(APP, path.join(root, 'app'), {
    recursive: true,
    filter: (src) => {
      const rel = path.relative(APP, src);
      return rel !== 'node_modules' && rel !== 'test';
    },
  });
  // Dependencies resolve to their real path, so a link is as good as a copy.
  fs.symlinkSync(path.join(APP, 'node_modules'), path.join(root, 'app', 'node_modules'));
  for (const f of files) {
    fs.mkdirSync(path.dirname(path.join(root, f)), { recursive: true });
    fs.copyFileSync(path.join(REPO, f), path.join(root, f));
  }
  return root;
}

function loadStaged(root) {
  const out = path.join(root, 'load-result.json');
  const env = Object.assign({}, process.env, { JWT_SECRET: 'j'.repeat(64) });
  delete env.DATABASE_URL;
  const proc = spawnSync(process.execPath, [LOADER, root, out], { cwd: root, env, encoding: 'utf8', timeout: 120000 });
  assert.equal(proc.status, 0, `the loader did not finish: ${proc.stderr.slice(-600)}`);
  return JSON.parse(fs.readFileSync(out, 'utf8'));
}

const staged = [];
function staging(files) {
  const root = stage(files);
  staged.push(root);
  return root;
}
test.after(() => {
  for (const root of staged) fs.rmSync(root, { recursive: true, force: true });
});

test('a publish of the manifest loads every module and reads the registry', () => {
  const root = staging(SHIPPED_FILES);
  // Nothing beside what the manifest ships: this root is the claim.
  assert.deepEqual(fs.readdirSync(root).sort(), ['app', 'config', 'contracts']);
  assert.deepEqual(M.missingUnder(root, manifest), []);
  const r = loadStaged(root);
  assert.deepEqual(r.failed, []);
  assert.ok(r.loaded >= 300, `only ${r.loaded} modules were loaded`);
  const real = require('../lib/signal_registry').sources().map((s) => s.id);
  assert.ok(real.length > 0);
  assert.deepEqual(r.registry, { ok: true, ids: real });
});

test('a publish of app/ alone fails the way the live host did', () => {
  const root = staging([]);
  assert.deepEqual(M.missingUnder(root, manifest), SHIPPED_FILES);
  const r = loadStaged(root);
  // The registry: the ENOENT behind "[signal_prefs] read: Error".
  assert.deepEqual(r.registry, { ok: false, code: 'ENOENT' });
  // The cover page gate, which server.js loads at start.
  const cover = r.failed.find((f) => f.file === 'app/lib/cover_page.js');
  assert.ok(cover, JSON.stringify(r.failed));
  assert.equal(cover.code, 'MODULE_NOT_FOUND');
  assert.equal(cover.missing, 'contracts/cover/flags.cjs');
  // Every failure is that one missing file: nothing else stops a module loading.
  for (const f of r.failed) assert.equal(f.missing, 'contracts/cover/flags.cjs', JSON.stringify(f));
});

test('each shipped file is needed: leaving one out breaks its reader and nothing else', () => {
  const noRegistry = loadStaged(staging(['contracts/cover/flags.cjs']));
  assert.deepEqual(noRegistry.failed, []);
  assert.deepEqual(noRegistry.registry, { ok: false, code: 'ENOENT' });

  const noFlags = loadStaged(staging(['config/signal_sources.json']));
  assert.equal(noFlags.registry.ok, true);
  assert.ok(noFlags.failed.some((f) => f.file === 'app/lib/cover_page.js' && f.code === 'MODULE_NOT_FOUND'));
});

// ── the command an operator runs ────────────────────────────────────────────

function cli(...args) {
  const proc = spawnSync(process.execPath, [CLI, ...args], { encoding: 'utf8', timeout: 60000 });
  return { code: proc.status, out: proc.stdout, err: proc.stderr };
}

test('--list prints what a publish ships, --check holds the manifest to the code', () => {
  const list = cli('--list');
  assert.equal(list.code, 0);
  assert.deepEqual(list.out.trim().split('\n'), manifest.ships.map((r) => r.path));
  const check = cli('--check');
  assert.equal(check.code, 0, check.err);
});

test('--present: 0 when the root is whole, 1 naming what is missing, 3 when it could not look, 2 for misuse', () => {
  const whole = cli('--present', staging(SHIPPED_FILES));
  assert.equal(whole.code, 0, whole.err);

  const bare = cli('--present', staging([]));
  assert.equal(bare.code, 1);
  for (const f of SHIPPED_FILES) assert.ok(bare.err.includes(f), f);
  assert.ok(!bare.err.includes('\n  app/'), 'app/ is there and was reported missing');

  // A directory where the file should be is not the file.
  const wrong = staging(['contracts/cover/flags.cjs']);
  fs.mkdirSync(path.join(wrong, 'config', 'signal_sources.json'), { recursive: true });
  assert.equal(cli('--present', wrong).code, 1);

  // Could not look is not "present" and not "missing".
  const nowhere = cli('--present', path.join(os.tmpdir(), 'no-such-publish-root-7f3a'));
  assert.equal(nowhere.code, 3);
  assert.match(nowhere.err, /COULD NOT CHECK/);

  for (const bad of [[], ['--stage'], ['--list', 'extra'], ['--present', 'a', 'b']]) {
    assert.equal(cli(...bad).code, 2, bad.join(' '));
  }
  // With no root it looks beside this app/, which is the checkout.
  assert.equal(cli('--present').code, 0);
});

// ── the deploy steps use it ─────────────────────────────────────────────────

test('docs/DEPLOY_COMMANDS.md publishes what the manifest lists, and prints the same list', () => {
  const doc = fs.readFileSync(path.join(REPO, 'docs', 'DEPLOY_COMMANDS.md'), 'utf8');
  const start = doc.indexOf('## What a web publish ships');
  assert.ok(start > 0, 'the section is gone');
  const section = doc.slice(start, doc.indexOf('\n## ', start + 1));
  assert.ok(section.includes('app/publish_manifest.json'));
  assert.ok(section.includes('node app/scripts/publish_manifest.js --list'));
  assert.ok(section.includes('node app/scripts/publish_manifest.js --present'));
  // The list written in the document is the manifest's, in order.
  const block = /```text\n([\s\S]*?)```/.exec(section);
  assert.ok(block, 'the section has no list');
  assert.deepEqual(block[1].trim().split('\n'), manifest.ships.map((r) => r.path));
  // The numbered publish step sends the reader here, not to "app/" alone.
  const step = doc.split('\n').findIndex((l) => /^5\. Publish /.test(l));
  assert.ok(step > 0, 'the numbered publish step is gone');
  const stepText = doc.split('\n').slice(step, step + 4).join(' ');
  assert.match(stepText, /publish_manifest\.json/);
  assert.match(stepText, /What a web publish\s+ships/);
});

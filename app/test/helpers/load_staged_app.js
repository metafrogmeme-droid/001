'use strict';
/**
 * Load every module of a staged copy of the website, and say what failed.
 *
 *   node load_staged_app.js <publish root> <result file>
 *
 * Run as its own process by the_publish_manifest_ships_what_the_website_reads
 * .test.js, against a directory that holds only what the publish manifest
 * ships. It requires every .js under <root>/app/lib and <root>/app/routes,
 * then reads the signal registry, and writes one JSON object:
 *
 *   loaded    how many modules loaded
 *   failed    [{ file, code, missing }] for each that threw; `missing` is the
 *             module or path the error named, relative to the root
 *   registry  { ok: true, ids } or { ok: false, code }
 *
 * A module that calls process.exit while loading is a failure with code
 * PROCESS_EXIT, not the end of the run.
 */
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(process.argv[2]);
const out = process.argv[3];
const app = path.join(root, 'app');

function walk(dir, acc = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) walk(p, acc);
    else if (e.name.endsWith('.js')) acc.push(p);
  }
  return acc;
}

const realExit = process.exit;
process.exit = (code) => { throw Object.assign(new Error('exit'), { code: 'PROCESS_EXIT', exitCode: code }); };

function missingOf(err, from) {
  if (!err) return null;
  if (typeof err.path === 'string') return path.relative(root, err.path);
  const m = /Cannot find module '([^']+)'/.exec(String(err.message || ''));
  if (!m) return null;
  return m[1].startsWith('.') ? path.relative(root, path.resolve(path.dirname(from), m[1])) : m[1];
}

const failed = [];
let loaded = 0;
for (const file of [...walk(path.join(app, 'lib')), ...walk(path.join(app, 'routes'))].sort()) {
  try {
    require(file);
    loaded += 1;
  } catch (err) {
    // The first file to need a missing module is the one that names it.
    const stack = String((err && err.requireStack && err.requireStack[0]) || file);
    failed.push({
      file: path.relative(root, file).split(path.sep).join('/'),
      code: (err && err.code) || (err && err.name) || 'Error',
      missing: missingOf(err, stack),
    });
  }
}

let registry;
try {
  const ids = require(path.join(app, 'lib', 'signal_registry.js')).sources().map((s) => s.id);
  registry = { ok: true, ids };
} catch (err) {
  registry = { ok: false, code: (err && err.code) || (err && err.name) || 'Error' };
}

fs.writeFileSync(out, JSON.stringify({ loaded, failed, registry }));
realExit(0);

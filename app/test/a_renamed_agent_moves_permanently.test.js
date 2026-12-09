'use strict';
/**
 * A RENAMED AGENT'S OLD ADDRESS STILL LANDS (9 December 2026).
 *
 * The owner's public wording rule: the site never calls anything safe. The
 * marketplace agent once served at /agents/safe-scalper is "Scalper" now, at
 * /agents/scalper: its title, og:title and card come from the bot's catalogue,
 * which renamed the preset (bot/skills/skill_registry.py, with the stored-key
 * map in bot/core/user_strategy_store.py). A link shared before the rename
 * must still land, so the old address answers a navigation page to the new
 * one, query kept. Not a 301: the live host follows a 3xx itself and would
 * serve the new page under the old address (lib/navigate.js, and
 * no_route_answers_a_redirect_the_host_would_follow.test.js). A meta refresh
 * with no delay is what search engines read as a permanent move.
 *
 * Driven against the REAL server.js in a child process: the move lives in
 * the /agents/:slug handler, and a unit test of the helper cannot see whether
 * the handler asks it. Both arms: the old slug moves, an ordinary slug is
 * served the agent page. Fetched with `redirect: 'manual'`, so a 3xx would be
 * seen as one rather than followed.
 */
const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const net = require('node:net');
const path = require('node:path');
const { spawn } = require('node:child_process');

const seo = require('../lib/agent_seo');
const { navigationTarget } = require('./helpers/navigation');

const APP = path.join(__dirname, '..');
let child;
let base;

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.once('error', reject);
    s.listen(0, '127.0.0.1', () => { const { port } = s.address(); s.close(() => resolve(port)); });
  });
}

function get(pathname) {
  return new Promise((resolve, reject) => {
    const req = http.get(`${base}${pathname}`, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({
        status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks).toString('utf8'),
      }));
    });
    req.on('error', reject);
  });
}

test.before(async () => {
  const port = await freePort();
  const env = { ...process.env, PORT: String(port), NODE_ENV: 'test' };
  delete env.DATABASE_URL;
  delete env.BOT_GATEWAY_URL;
  env.BOT_SYNC_SECRET = 'b'.repeat(48);
  env.JWT_SECRET = 'j'.repeat(64);
  child = spawn(process.execPath, ['server.js'], { cwd: APP, env, stdio: ['ignore', 'pipe', 'pipe'] });
  let log = '';
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`server did not listen:\n${log.slice(-2000)}`)), 20000);
    const onData = (buf) => {
      log += buf.toString();
      if (log.includes(`running on port ${port}`)) { clearTimeout(timer); resolve(); }
    };
    child.stdout.on('data', onData);
    child.stderr.on('data', onData);
    child.on('exit', (code) => { clearTimeout(timer); reject(new Error(`server exited ${code}:\n${log.slice(-2000)}`)); });
  });
  base = `http://127.0.0.1:${port}`;
});

test.after(() => {
  if (child && !child.killed) child.kill('SIGTERM');
});

test('the rename map names the one agent renamed, and its new slug is a slug', () => {
  assert.deepStrictEqual({ ...seo.RENAMED_SLUGS }, { 'safe-scalper': 'scalper' });
  for (const [from, to] of Object.entries(seo.RENAMED_SLUGS)) {
    assert.ok(seo.SLUG_RE.test(from) && seo.SLUG_RE.test(to), `${from} -> ${to}`);
    assert.ok(!/safe/.test(to), `${to} says safe`);
  }
  assert.strictEqual(seo.renamedAgentPath('dip-sniper', '/agents/dip-sniper'), null);
  assert.strictEqual(seo.renamedAgentPath('SAFE-SCALPER', '/agents/SAFE-SCALPER?ref=x'), '/agents/scalper?ref=x');
});

test('/agents/safe-scalper sends the browser to /agents/scalper, with no 3xx', async () => {
  const r = await fetch(`${base}/agents/safe-scalper`, { redirect: 'manual' });
  assert.strictEqual(await navigationTarget(r), '/agents/scalper');
});

test('the query a shared link carried survives the move', async () => {
  const r = await fetch(`${base}/agents/safe-scalper?utm_source=x&ref=7`, { redirect: 'manual' });
  assert.strictEqual(await navigationTarget(r), '/agents/scalper?utm_source=x&ref=7');
});

test('the old address is not served the agent page under its old name', async () => {
  const r = await get('/agents/safe-scalper');
  assert.doesNotMatch(r.body, /<div id="sa-root">/, 'the old address served the agent page itself');
});

test('the new address and an ordinary agent are served the agent page, not moved', async () => {
  for (const slug of ['scalper', 'dip-sniper']) {
    const r = await get(`/agents/${slug}`);
    assert.strictEqual(r.status, 200, slug);
    assert.match(r.headers['content-type'] || '', /text\/html/, slug);
    // No gateway in this child, so the head is the generic directory card;
    // the body is the agent page, which reads its slug from the address.
    assert.match(r.body, /<div id="sa-root">/, `${slug}: served the agent page`);
    assert.strictEqual(r.headers.location, undefined, `${slug}: not moved`);
  }
});

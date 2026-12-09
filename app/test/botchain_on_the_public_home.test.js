/**
 * The public homepage is the Express app, not website/index.html.
 *
 * www.humanoid-traders.com is served by app.get('/') from
 * app/public/index.html (app/server.js). A section that exists only in the
 * marketing build under website/ is invisible after a republish of app/.
 * This asks the running server, the same paths Mule Pages serves.
 *
 * The BOT Chain block led the homepage until 9 Dec 2026, when the owner-
 * approved homepage moved it to /proof (Proof of PnL, the page about what a
 * record does and does not prove). So the block is asked for on GET /proof,
 * GET / is held to linking /proof without a second copy, and the homepage-
 * only placement checks (above the doors, the sticky CTA stepping aside)
 * went with the placement.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');

const APP = path.join(__dirname, '..');
const PORT = 18771;

let child;
let base;

function get(pathname) {
  return new Promise((resolve, reject) => {
    const req = http.get(`${base}${pathname}`, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({
        status: res.statusCode,
        type: res.headers['content-type'] || '',
        body: Buffer.concat(chunks).toString('utf8'),
      }));
    });
    req.on('error', reject);
  });
}

test.before(async () => {
  const env = { ...process.env, PORT: String(PORT), NODE_ENV: 'test' };
  delete env.DATABASE_URL;
  env.BOT_SYNC_SECRET = 'b'.repeat(48);
  env.JWT_SECRET = 'j'.repeat(64);
  child = spawn(process.execPath, ['server.js'], {
    cwd: APP,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let log = '';
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error(`server did not listen:\n${log.slice(-2000)}`));
    }, 20000);
    const onData = (buf) => {
      log += buf.toString();
      if (log.includes(`running on port ${PORT}`)) {
        clearTimeout(timer);
        resolve();
      }
    };
    child.stdout.on('data', onData);
    child.stderr.on('data', onData);
    child.on('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`server exited ${code}:\n${log.slice(-2000)}`));
    });
  });
  base = `http://127.0.0.1:${PORT}`;
});

test.after(() => {
  if (child && !child.killed) child.kill('SIGTERM');
});

test('GET / links /proof and carries no second copy of the BOT Chain block', async () => {
  const res = await get('/');
  assert.equal(res.status, 200);
  assert.match(res.type, /text\/html/);
  assert.ok(res.body.includes('href="/proof"'), 'the homepage no longer links /proof');
  assert.ok(!res.body.includes('id="botchain"'), 'the BOT Chain block is on both pages');
  assert.ok(!res.body.includes('https://scan.botchain.ai'), 'a BOT Chain link stayed on the homepage');
});

test('GET /proof is the Express page and it shows the two BOT Chain origins', async () => {
  const res = await get('/proof');
  assert.equal(res.status, 200);
  assert.match(res.type, /text\/html/);
  const html = res.body;
  const hrefs = [...html.matchAll(/href="([^"]*)"/g)].map((m) => m[1]);
  assert.ok(hrefs.includes('https://botchain.ai'), 'https://botchain.ai is not an href on GET /proof');
  assert.ok(hrefs.includes('https://scan.botchain.ai'), 'https://scan.botchain.ai is not an href on GET /proof');
  assert.ok(html.includes('>https://botchain.ai<'), 'the botchain.ai link text is not the URL');
  assert.ok(html.includes('>https://scan.botchain.ai<'), 'the scan link text is not the URL');
  assert.ok(html.includes('0x2554160560747dF51873171FBD838bbDEEdf9093'));
  assert.ok(html.includes('0xd229cab8bE1a674802DA9Fa847CFEdD7eAb7f11F'));
  assert.ok(html.includes('0x2a6e494dad3eb2798433d683cba83ac94fb9bb2a8dfe8f75d8a775d6befb57ed'));
  assert.ok(html.includes('0x7627bf71be3f1b54403ba88b9f901deeaa9ca5970374172b8361cd225fa58d5f'));
  assert.ok(hrefs.includes('https://bohr-seal-verify.vercel.app/mainnet'));
  assert.match(html, /not proof that what the file says is true/);
  assert.match(html, /not a trading result/);
  assert.match(html, /not a profit proof/);
  assert.match(html, /one confirmed fill/);
  assert.match(html, /chain id 50383/);
  assert.match(html, /two Anchored events/);
  assert.match(html, /class="bc-flow"/);
  assert.doesNotMatch(html, /no Anchored event/);
  const at = (needle) => {
    const i = html.indexOf(needle);
    assert.ok(i >= 0, `missing ${needle}`);
    return i;
  };
  assert.ok(at('<h1') < at('id="botchain"'));
  // Before the page's closing disclaimer, so it is read as part of the page.
  assert.ok(at('id="botchain"') < at('<section class="panel reveal-on-scroll disclaimer"'));
  const flow = html.slice(at('class="bc-flow"'), at('data-i18n-html="bc.body"'));
  assert.ok(flow.indexOf('Somnia testnet session') < flow.indexOf('Keccak-256 hash'));
  assert.ok(flow.indexOf('Keccak-256 hash') < flow.indexOf('BOT Chain commitment'));
  // The step before the commitment is the PUBLISHER's hash. "Hashed on your
  // machine" there read as if checking a file anchors it (audit, 2026-11-07).
  assert.match(flow, /The publisher hashed this file\. Only the hash went on chain\./);
  assert.doesNotMatch(flow, /on your machine/);
});

test('the routes that serve / and /proof are still public/index.html and public/proof.html', () => {
  const server = fs.readFileSync(path.join(APP, 'server.js'), 'utf8');
  assert.match(server,
    /app\.get\('\/', \(req, res\) => \{ res\.setHeader\('Cache-Control', 'no-cache'\); res\.sendFile\(path\.join\(__dirname, 'public', 'index\.html'\)\); \}\)/);
  assert.match(server,
    /app\.get\('\/proof', \(req, res\) => \{ res\.setHeader\('Cache-Control', 'no-cache'\); res\.sendFile\(path\.join\(__dirname, 'public', 'proof\.html'\)\); \}\)/);
});

test('every locale keeps the two origin hrefs inside the translated section', () => {
  const i18n = require('../public/js/i18n.js');
  const codes = i18n.LANGS.map((l) => l.code);
  const body = i18n.STRINGS['bc.body'];
  assert.ok(body, 'bc.body is missing');
  for (const code of codes) {
    const html = body[code];
    assert.ok(html, `bc.body is missing ${code}`);
    assert.ok(html.includes('href="https://botchain.ai"'), `${code} dropped https://botchain.ai`);
    assert.ok(html.includes('href="https://scan.botchain.ai"'), `${code} dropped https://scan.botchain.ai`);
    assert.ok(html.includes('href="https://bohr-seal-verify.vercel.app/mainnet"'),
      `${code} dropped the verifier`);
    assert.match(html, /677/);
    assert.match(html, /50383/);
  }
});

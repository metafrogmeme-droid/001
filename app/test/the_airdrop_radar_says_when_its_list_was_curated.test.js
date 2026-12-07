'use strict';
/**
 * THE AIRDROP & TESTNET RADAR SAYS WHEN ITS LIST WAS CURATED, AND THE DATE IS
 * THE LIST'S OWN.
 *
 * On 7 December 2026 the Markets panel said "Curated 2026-01" over two
 * testnets that had since become mainnets (Monad's mainnet went live on
 * 24 November 2025; MegaETH's site now leads with its mainnet and its token).
 * The date was a constant in `app/lib/airdrops.js`, apart from the list it
 * dated, so refreshing one could leave the other behind. A list loaded from
 * AIRDROP_CATALOG_PATH was printed under the shipped list's date.
 *
 * The list and its date now live in one file, `app/data/airdrop_catalog.json`.
 * An override file may carry its own date. An undated one (the older bare
 * array) is said to be undated, never given the shipped date. These drive the
 * lib, the Markets panel's real loader and the chat card, and hold the
 * shipped list to the panel's own rules: neutral words, read-only, an https
 * official link for each campaign, and the confirm-on-the-official-link note.
 */
process.env.JWT_SECRET = 'j'.repeat(64);
delete process.env.DATABASE_URL;
delete process.env.AIRDROP_CATALOG_PATH;

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const { codeOnly } = require('./helpers/code_only');
const { loaderBodies } = require('./helpers/loaders');

const airdrops = require('../lib/airdrops');

const FILE = path.join(__dirname, '..', 'data', 'airdrop_catalog.json');
const LIB = path.join(__dirname, '..', 'lib', 'airdrops.js');

function shipped() {
  return JSON.parse(fs.readFileSync(FILE, 'utf8'));
}

/** Run `fn` (awaited) with AIRDROP_CATALOG_PATH pointing at a file holding
 *  `content`; the variable and the file are gone after. */
async function withOverride(content, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'airdrop-date-'));
  const file = path.join(dir, 'catalog.json');
  fs.writeFileSync(file, typeof content === 'string' ? content : JSON.stringify(content));
  process.env.AIRDROP_CATALOG_PATH = file;
  try {
    return await fn();
  } finally {
    delete process.env.AIRDROP_CATALOG_PATH;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const CUSTOM = [{
  key: 'custom', name: 'Custom Campaign', project_type: 'test', chains: ['testnet'],
  status: 'live', costs: 'free', effort: 'low', steps: ['a', 'b'], official_url: 'https://example.org',
}];

// ── the date is the file's ───────────────────────────────────────────────────

test('the curated date and the list are the data file\'s, and the lib writes neither', () => {
  const f = shipped();
  assert.match(f.curated_at, /^\d{4}-\d{2}-\d{2}$/, 'the file states the day it was curated');
  assert.ok(Array.isArray(f.campaigns) && f.campaigns.length >= 3);
  assert.equal(airdrops.CURATED_AT, f.curated_at);
  assert.deepEqual(airdrops.SEED_CATALOG, f.campaigns);
  const r = airdrops.getPublicAirdropRadar();
  assert.equal(r.curated_at, f.curated_at);
  assert.deepEqual(r.campaigns.map((c) => c.key), f.campaigns.map((c) => c.key));
  const code = codeOnly(fs.readFileSync(LIB, 'utf8'));
  assert.ok(!/['"`]\d{4}-\d{2}/.test(code), 'the lib holds a date of its own');
  assert.ok(!/https?:\/\//.test(code), 'the lib holds a campaign link of its own');
});

test('an override file states its own date; an undated one is said to be undated, never the shipped date', async () => {
  await withOverride({ curated_at: '2026-11-30', campaigns: CUSTOM }, () => {
    const r = airdrops.getPublicAirdropRadar();
    assert.equal(r.curated_at, '2026-11-30');
    assert.deepEqual(r.campaigns.map((c) => c.key), ['custom']);
  });
  await withOverride(CUSTOM, () => {
    const r = airdrops.getPublicAirdropRadar();
    assert.equal(r.curated_at, null, 'a bare list states no date');
    assert.deepEqual(r.campaigns.map((c) => c.key), ['custom']);
  });
  await withOverride({ curated_at: 'soon', campaigns: CUSTOM }, () => {
    assert.equal(airdrops.getPublicAirdropRadar().curated_at, null, 'a date that is not a date is not stated');
  });
  await withOverride({ curated_at: '2026-11-30', campaigns: [] }, () => {
    const r = airdrops.getPublicAirdropRadar();
    assert.equal(r.curated_at, shipped().curated_at, 'an empty list never blanks the radar');
    assert.deepEqual(r.campaigns.map((c) => c.key), shipped().campaigns.map((c) => c.key));
  });
  await withOverride('{not json', () => {
    const r = airdrops.getPublicAirdropRadar();
    assert.equal(r.curated_at, shipped().curated_at, 'a broken file falls back to the shipped list and its date');
  });
});

test('a signed-in radar reads the same list and date as the public one', async () => {
  await withOverride({ curated_at: '2026-11-30', campaigns: CUSTOM }, async () => {
    const r = await airdrops.getUserAirdropRadar(null);
    assert.equal(r.curated_at, '2026-11-30');
    assert.deepEqual(r.campaigns.map((c) => c.key), ['custom']);
  });
});

// ── the panel and the card ───────────────────────────────────────────────────

const DASH = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8'));
const APPJS = codeOnly(fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'app.js'), 'utf8'));

function braced(src, start) {
  let depth = 0;
  for (let j = start; j < src.length; j++) {
    if (src[j] === '{') depth++;
    else if (src[j] === '}') { depth--; if (depth === 0) return src.slice(start, j + 1); }
  }
  assert.fail('unbalanced braces');
}

function fnText(src, name) {
  const i = src.indexOf(`function ${name}(`);
  assert.ok(i >= 0, `function ${name} not found`);
  return src.slice(i, src.indexOf('{', i)) + braced(src, src.indexOf('{', i));
}

/** The Markets panel's real airdrop loader, signed out, over `data`. */
async function panel(data) {
  const calls = loaderBodies(DASH).filter((l) => l.target === "C('airdrops')");
  assert.equal(calls.length, 1, "expected one renderPanel(C('airdrops')) call");
  const body = calls[0].body;
  const at = body.indexOf('async () =>');
  const fn = body.slice(at, body.indexOf('{', at)) + braced(body, body.indexOf('{', at));
  return vm.runInNewContext(
    `${fnText(APPJS, 'esc')}\n${fnText(APPJS, 'mustRead')}
     const window = {};
     const LOGGED_IN = false;
     const fetchJSON = async () => ({ ok: true, status: 200, data });
     (${fn})()`,
    { data }, { timeout: 5000 });
}

test('the panel says when the list was curated, or that it does not say, and keeps the confirm note', async () => {
  const dated = await panel(airdrops.getPublicAirdropRadar());
  assert.ok(dated.includes(`Curated ${shipped().curated_at} — campaigns churn, always confirm on the official link.`), dated);
  assert.equal((dated.match(/verify everything there before acting\./g) || []).length, shipped().campaigns.length,
    'every campaign keeps its own confirm note');
  const undated = await withOverride(CUSTOM, () => panel(airdrops.getPublicAirdropRadar()));
  assert.ok(undated.includes('Curation date not stated — campaigns churn, always confirm on the official link.'), undated);
  assert.ok(!/Curated (null|undefined|\s*—)/.test(undated), 'an absent date is said, not printed blank');
});

test('the chat card says the list\'s date, or that none is stated', async () => {
  const card = await airdrops.airdropChatCard(null);
  assert.match(card.reply_html, new RegExp(`curated ${shipped().curated_at}, guided-only`));
  const undated = await withOverride(CUSTOM, () => airdrops.airdropChatCard(null));
  assert.match(undated.reply_html, /curation date not stated, guided-only/);
  assert.doesNotMatch(undated.reply_html, /curated (null|undefined)/);
});

// ── the shipped list ─────────────────────────────────────────────────────────

test('the shipped list: neutral words, an https official link each, and the confirm note', () => {
  const r = airdrops.getPublicAirdropRadar();
  assert.equal(r.read_only, true);
  assert.match(r.verify_note, /always confirm details on the official link before acting/);
  const words = [r.participation, r.anti_sybil, r.verify_note];
  for (const c of shipped().campaigns) {
    assert.match(c.official_url, /^https:\/\/[^\s]+$/, `${c.key}: an https official link`);
    words.push(c.name, c.project_type, c.notes, ...(c.requirements || []), ...(c.steps || []));
  }
  const loaded = words.filter((w) => /\bsafe(ly|ty)?\b|\bguaranteed?\b|\brisk[- ]free\b/i.test(String(w)));
  assert.deepEqual(loaded, [], 'the radar describes; it does not reassure');
});

test('the two testnets that became mainnets are no longer offered as testnets', () => {
  // Monad: mainnet live 24 November 2025 (monad.xyz/blog/get-started-on-monad-mainnet).
  // MegaETH: megaeth.com leads with its mainnet and the MEGA token.
  const keys = shipped().campaigns.map((c) => c.key);
  for (const gone of ['monad-testnet', 'megaeth-testnet']) assert.ok(!keys.includes(gone), gone);
  for (const c of shipped().campaigns) {
    assert.ok(!['ended', 'snapshot'].includes(c.status), `${c.key}: a campaign that ended is not on the list`);
  }
});

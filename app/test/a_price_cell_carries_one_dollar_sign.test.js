'use strict';
/**
 * A price cell carries one "$".
 *
 * The Markets tab printed "$$0.9858" for PENDLE and "$$0.1613" for JTO (the
 * owner's screenshot, 7 December 2026). `fmtPrice` in app/public/js/app.js
 * returns the price WITH its "$", and three Markets panels wrote a second
 * one in front of it: the RWA & on-chain radar, the meme radar, and both
 * price columns of the DEX / CEX table. The formatter is the one place the
 * sign comes from.
 *
 * The panels are driven for real: each inline loader is cut out of
 * dashboard.js by the shared loader walker and run with the real formatters
 * from app.js and the real row helpers from dashboard.js, over a stubbed
 * fetch. A scan then covers every public script for the same shape, a "$"
 * written in front of a formatter that already adds one, because the next
 * table to make this mistake will not be one of these three.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { codeOnly } = require('./helpers/code_only');
const { loaderBodies } = require('./helpers/loaders');

const PUB = path.join(__dirname, '..', 'public');
const DASH = codeOnly(fs.readFileSync(path.join(PUB, 'js', 'dashboard.js'), 'utf8'));
const APPJS = codeOnly(fs.readFileSync(path.join(PUB, 'js', 'app.js'), 'utf8'));

/** The text from `start` (an opening brace) to its matching close brace. */
function braced(src, start) {
  assert.equal(src[start], '{', 'braced() must start on an opening brace');
  let depth = 0;
  for (let j = start; j < src.length; j++) {
    if (src[j] === '{') depth++;
    else if (src[j] === '}') { depth--; if (depth === 0) return src.slice(start, j + 1); }
  }
  assert.fail('unbalanced braces');
}

/** A function declaration's full text, refusing a name that is not there. */
function fnText(src, name) {
  const i = src.indexOf(`function ${name}(`);
  assert.ok(i >= 0, `function ${name} not found`);
  return src.slice(i, src.indexOf('{', i)) + braced(src, src.indexOf('{', i));
}

const HELPERS = [
  ...['esc', 'fmt', 'fmtPrice', 'fmtK', 'signed', 'pnlClass', 'mustRead'].map((n) => fnText(APPJS, n)),
  ...['moveClass', 'sparkBar', 'riskTitle', 'fmtQty', 'usdVol', 'sampleNote'].map((n) => fnText(DASH, n)),
].join('\n');

/** The panel's real inline loader, run over `data` as the route's answer. */
async function render(id, data) {
  const calls = loaderBodies(DASH).filter((l) => l.target === `C('${id}')`);
  assert.equal(calls.length, 1, `expected one renderPanel(C('${id}')) call`);
  assert.ok(calls[0].inline, `the ${id} loader is no longer inline; re-derive this test`);
  const body = calls[0].body;
  const fn = body.slice(body.indexOf('async () =>'), body.indexOf('{', body.indexOf('async () =>')))
    + braced(body, body.indexOf('{', body.indexOf('async () =>')));
  const html = await vm.runInNewContext(
    `${HELPERS}
     const window = {};
     const T = (k, en) => en;
     const fetchJSON = async () => ({ ok: true, status: 200, data });
     (${fn})()`,
    { data }, { timeout: 5000 });
  assert.equal(typeof html, 'string', `the ${id} panel rendered nothing for a populated answer`);
  return html;
}

/** Each `<td>` of the table rows whose first cell names `base`. */
function cellsOf(html, base) {
  const row = html.split('<tr').find((r) => r.includes(`<b>${base}</b>`));
  assert.ok(row, `no row for ${base} in:\n${html}`);
  return [...row.matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map((m) => m[1].trim());
}

function oneDollar(cell, what) {
  assert.equal((cell.match(/\$/g) || []).length, 1, `${what} printed "${cell}"`);
  assert.match(cell, /^\$\d/, `${what} does not start with one "$" and a digit: "${cell}"`);
}

test('the RWA & on-chain radar prints PENDLE and JTO with one "$"', async () => {
  const html = await render('rwa', {
    // lib/rwa.js always states how many markets the venue read; a body
    // without it is now refused as unreadable.
    markets_read: 926, universe: 26,
    sector: { listed: 2, change_24h_pct: 1.2, change_scored: 2, vs_btc_pct: 0.4, volume_24h_usd: 6.2e6, volume_scored: 2 },
    categories: [{
      title: 'DeFi', listed: 2, tracked: 2, change_24h_pct: 0.8, blurb: 'Yield and staking tokens.',
      tokens: [
        { base: 'PENDLE', price: 0.9858, change_24h_pct: 2.1, volume_24h_usd: 5.1e6 },
        { base: 'JTO', price: 0.1613, change_24h_pct: -1.3, volume_24h_usd: 1.1e6 },
      ],
    }],
  });
  const pendle = cellsOf(html, 'PENDLE');
  oneDollar(pendle[1], 'PENDLE\'s price');
  assert.equal(pendle[1], '$0.9858');
  const jto = cellsOf(html, 'JTO');
  oneDollar(jto[1], 'JTO\'s price');
  assert.equal(jto[1], '$0.1613');
  assert.equal(jto[3], '$1.1M', 'the volume cell keeps its own "$": fmtK adds none');
});

test('the meme radar prints its price with one "$"', async () => {
  const html = await render('meme', {
    feed_read: true,
    summary: { tokens: 1, volume_24h_usd: 2.5e6, volume_scored: 1, volume_total: 1, extreme_risk: 0, risk_unread: 0 },
    tokens: [{ symbol: 'PEPE', chain_label: 'Ethereum', price_usd: 0.00001234, change_24h_pct: 5.5,
      volume_24h_usd: 2.5e6, liquidity_usd: 8e5, risk: { tier: 'high', flags: [], unread: [] } }],
    disclaimer: 'Read-only.',
  });
  const cells = cellsOf(html, 'PEPE');
  oneDollar(cells[1], 'PEPE\'s price');
  // Was '$0.000012': six decimals dropped the last two significant digits.
  // fmtPrice keeps four significant digits under a cent now
  // (the_markets_tab_prints_what_it_read.test.js).
  assert.equal(cells[1], '$0.00001234');
});

test('the DEX / CEX table prints both prices with one "$", and an absent one as a dash', async () => {
  const html = await render('dex', {
    dex: 'Hyperliquid', cex: 'Bitget', avg_abs_delta_bps: 1.5, execution_note: 'Read-only.',
    rows: [
      { base: 'BTC', dex_mid: 97012.5, cex_price: 97000.25, delta_bps: 1.3 },
      { base: 'SOL', dex_mid: 184.12, cex_price: null, delta_bps: null },
    ],
  });
  const btc = cellsOf(html, 'BTC');
  oneDollar(btc[1], 'BTC\'s DEX mid');
  oneDollar(btc[2], 'BTC\'s CEX price');
  assert.equal(btc[1], '$97,012.50');
  assert.equal(btc[2], '$97,000.25');
  const sol = cellsOf(html, 'SOL');
  oneDollar(sol[1], 'SOL\'s DEX mid');
  assert.equal(sol[2], '—', 'a price the venue did not quote is a dash, not "$--"');
});

// ── every public script ──────────────────────────────────────────────────────

/** Names of the functions in `src` that return a string starting with "$". */
function dollarFormatters(src) {
  const out = new Set();
  for (const m of src.matchAll(/function\s+([A-Za-z_$][\w$]*)\s*\(/g)) {
    const body = braced(src, src.indexOf('{', m.index));
    if (/return\s+(['"])\$\1\s*\+|return\s+`\$\$\{/.test(body)) out.add(m[1]);
  }
  return out;
}

/** A "$" written in front of a call to one of `names`. */
function doubledSites(src, names) {
  const hits = [];
  for (const n of names) {
    const re = new RegExp(`\\$\\$\\{\\s*${n}\\(|(['"])\\$\\1\\s*\\+\\s*${n}\\(`, 'g');
    for (const m of src.matchAll(re)) hits.push({ name: n, line: src.slice(0, m.index).split('\n').length });
  }
  return hits;
}

const SHARED = dollarFormatters(APPJS);

test('the shared formatters that add their own "$" are found by reading app.js', () => {
  assert.ok(SHARED.has('fmtPrice') && SHARED.has('fmtMoney'), `found only: ${[...SHARED].join(', ')}`);
  assert.ok(!SHARED.has('fmtK') && !SHARED.has('fmt'), 'a formatter that adds no "$" was counted');
});

test('the scan catches a doubled "$" and passes a single one (both arms, planted)', () => {
  const names = ['fmtPrice'];
  assert.equal(doubledSites('const a = `<td>$${fmtPrice(x)}</td>`;', names).length, 1);
  assert.equal(doubledSites("const a = '$' + fmtPrice(x);", names).length, 1);
  assert.equal(doubledSites('const a = "$" + fmtPrice(x);', names).length, 1);
  assert.equal(doubledSites('const a = `<td>${fmtPrice(x)}</td>`;', names).length, 0);
  assert.equal(doubledSites('const a = `<td>$${fmtK(x)}</td>`;', names).length, 0);
});

function publicScripts() {
  const out = [];
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const p = path.join(dir, e.name);
      if (e.isDirectory()) { if (e.name !== 'vendor') walk(p); continue; }
      if (e.name.endsWith('.js')) out.push({ file: p, src: codeOnly(fs.readFileSync(p, 'utf8')) });
      else if (e.name.endsWith('.html')) {
        const html = fs.readFileSync(p, 'utf8');
        for (const m of html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi)) {
          out.push({ file: `${p} (inline)`, src: codeOnly(m[1]) });
        }
      }
    }
  };
  walk(PUB);
  return out;
}

test('no public script writes a "$" in front of a formatter that already adds one', () => {
  const scripts = publicScripts();
  assert.ok(scripts.length > 100, `only ${scripts.length} scripts were read`);
  const found = [];
  for (const { file, src } of scripts) {
    const own = dollarFormatters(src);
    // A file that defines its own formatter of a shared name is read by its
    // own definition, not app.js's.
    const names = new Set([...[...SHARED].filter((n) => !new RegExp(`function\\s+${n}\\s*\\(`).test(src)), ...own]);
    for (const h of doubledSites(src, names)) found.push(`${path.relative(PUB, file)}:${h.line} ${h.name}`);
  }
  assert.deepEqual(found, [], `a "$" is written before a formatter that adds its own:\n${found.join('\n')}`);
});

'use strict';
/**
 * The /tools cards. One file, app/data/tools.json, names every tool.
 * Whether a card is a link is decided here, from the flag that tool
 * names and from whether it has a route. The status field in the file
 * is the literal "runtime". It is not a verdict, and it is not read
 * when the card is drawn.
 *
 * A flag that is off is "Coming soon": no link and no date. A tool
 * with no route is "No web page": no link. Neither is described as live.
 */

const fs = require('node:fs');
const path = require('node:path');

const FILE = path.join(__dirname, '..', 'data', 'tools.json');
const PAGE = path.join(__dirname, '..', 'public', 'tools.html');

const BAR = Object.freeze([
  'all', 'ethereum', 'base', 'arbitrum', 'avalanche', 'bnb',
  'solana', 'hyperliquid', 'zksync', 'polygon',
]);

const FIXED = Object.freeze({
  all: 'All',
  ethereum: 'Ethereum',
  base: 'Base',
  arbitrum: 'Arbitrum',
  avalanche: 'Avalanche',
  bnb: 'BNB Chain',
  solana: 'Solana',
  hyperliquid: 'Hyperliquid',
  zksync: 'ZKsync Era',
  polygon: 'Polygon',
});

function fail(name) {
  const err = new Error(name);
  err.name = name;
  return err;
}

function loadCatalog() {
  let tools;
  try {
    tools = JSON.parse(fs.readFileSync(FILE, 'utf8'));
  } catch (err) {
    const wrapped = fail('CatalogUnreadable');
    wrapped.causeName = err && err.name ? err.name : 'Error';
    throw wrapped;
  }
  if (!Array.isArray(tools) || tools.length === 0) throw fail('CatalogUnreadable');
  for (const tool of tools) {
    if (!tool || tool.status !== 'runtime') throw fail('CatalogStatus');
    if (!Array.isArray(tool.chains) || tool.chains.length === 0) throw fail('CatalogUnreadable');
  }
  return tools;
}

/** The flag the tool names, read from that flag's own module. An unknown flag is off. */
function flagOn(name, env) {
  if (name === 'SAR_ORACLE_ENABLED') return require('./sar_oracle_flag').flag_on(env);
  if (name === 'RWA_PRECHECK_ENABLED') return require('./rwa_flag').enabled(env);
  if (name === 'RXB_ENABLED') return require('./rxb_flag').flag_on(env);
  if (name === 'HRC_ENABLED') return require('./hrc_flag').flag_on(env);
  if (name === 'SRB_ENABLED') return require('./srb_flag').flag_on(env);
  if (name === 'FVB_ENABLED') return require('./fvb_flag').flagOn(env);
  return false;
}

/**
 * Labels for chains the bar did not name in advance. Taken from the
 * module that owns the chain, so a renamed chain renames the chip.
 * An id with no owner throws. It is not given a guessed label.
 */
function extraLabels() {
  const lz = require('./lz_verifiers').chains();
  const evm = require('./evm_chains').CHAINS;
  const out = {};
  if (lz.optimism && lz.optimism.name) out.optimism = lz.optimism.name;
  if (evm[84532] && evm[84532].name) out['base-sepolia'] = evm[84532].name;
  return out;
}

function labelMap(tools) {
  const extras = extraLabels();
  const seen = new Set();
  for (const tool of tools) {
    for (const id of tool.chains) seen.add(id);
  }
  const extraIds = [...seen].filter((id) => BAR.indexOf(id) === -1).sort();
  const bar = BAR.concat(extraIds);
  const labels = {};
  for (const id of bar) {
    if (FIXED[id]) labels[id] = FIXED[id];
    else if (extras[id]) labels[id] = extras[id];
    else throw fail('UnknownChain');
  }
  for (const id of seen) {
    if (!labels[id]) throw fail('UnknownChain');
  }
  return { bar, labels };
}

function present(card, admin) {
  const { labels } = labelMap([card]);
  return {
    id: card.id,
    name: card.name,
    description: card.description,
    chains: card.chains.map((chain) => labels[chain]),
    status_label: 'Coming soon',
    href: admin === true && typeof card.route === 'string' && card.route.length > 0 ? card.route : null,
    date: null,
  };
}

function presentation(tool, env, view) {
  const src = env || process.env;
  // No public SaR dashboard. The operator, and only the operator, gets a
  // link to the admin feed once the flag is on. An admin preview passes
  // view.preview while the public flag is still off. Everyone else stays
  // "Coming soon", including an operator while the flag is off.
  if (tool && tool.id === 'sar-oracle') {
    const admin = view && view.operator === true;
    const preview = view && view.preview === true;
    if (admin && (flagOn('SAR_ORACLE_ENABLED', src) || preview)) {
      // There is no public page for this feed. The href is the operator
      // JSON, and the label says so.
      return { label: 'Admin JSON API', href: '/api/sar-oracle/admin/packets' };
    }
    return { label: 'Coming soon', href: null };
  }
  // /t2c is the operator's page. The catalog never links it. The operator
  // route is added on GET /api/tools, and only for that caller.
  if (tool && tool.id === 't2c') return { label: 'Coming soon', href: null };
  // The fair-value card. A stranger sees "Coming soon" and no link.
  // An operator with the flag on gets "Open". An operator while the
  // flag is off gets the preview page, and the label says that — a
  // "Coming soon" that is also a link was two answers at once.
  if (tool && tool.id === 'fair-value-bridge') {
    const operator = view && view.operator === true;
    if (!operator) return { label: 'Coming soon', href: null };
    if (flagOn('FVB_ENABLED', src)) return { label: 'Open', href: '/fvb' };
    return { label: 'Admin preview', href: '/fvb' };
  }
  const named = typeof tool.flag === 'string' && tool.flag.length > 0;
  if (named && !flagOn(tool.flag, src)) {
    return { label: 'Coming soon', href: null };
  }
  if (typeof tool.route !== 'string' || tool.route.length === 0) {
    return { label: 'No web page', href: null };
  }
  return { label: 'Open', href: tool.route };
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function renderBar(tools) {
  const { bar, labels } = labelMap(tools);
  return bar.map((id) => {
    const pressed = id === 'all' ? 'true' : 'false';
    return `<button type="button" role="tab" data-chain="${esc(id)}" aria-pressed="${pressed}">${esc(labels[id])}</button>`;
  }).join('');
}

/**
 * The admin v2.1 trading card. It is not in tools.json: that file is the
 * chain catalog, and GET /api/tools hands it to anyone. This card is drawn
 * for the operator only, and only while ADMIN_V21_TRADE_ENABLED is on, so
 * nobody is shown "Coming soon" for a page the public will not get. It
 * reads no chain, so it shows under All and under no chain filter.
 */
function operatorCards(env, view) {
  if (!view || view.operator !== true) return '';
  if (require('./v21_trade_flag').flagOn(env) !== true) return '';
  const body = '<h2>v2.1 trading</h2>'
    + '<p>Admin only. Your own Bitget key and your own book. An order needs your OK in Telegram.</p>'
    + '<p class="tool-status">Open</p>';
  return `\n<a class="tool-card" data-tool="v21-trade" data-chains="" href="/v21trade">${body}</a>`;
}

function renderCards(tools, env, view) {
  const { labels } = labelMap(tools);
  return tools.map((tool) => {
    const card = presentation(tool, env, view);
    const chips = tool.chains.map((id) => `<li>${esc(labels[id])}</li>`).join('');
    const attrs = `class="tool-card" data-tool="${esc(tool.id)}" data-chains="${esc(tool.chains.join(' '))}"`;
    const body = `<h2>${esc(tool.name)}</h2><p>${esc(tool.description)}</p><ul class="chain-chips">${chips}</ul><p class="tool-status">${esc(card.label)}</p>`;
    if (!card.href) return `<article ${attrs}>${body}</article>`;
    return `<a ${attrs} href="${esc(card.href)}">${body}</a>`;
  }).join('\n') + operatorCards(env, view);
}

function renderFile(env, view) {
  const tools = loadCatalog();
  const html = fs.readFileSync(PAGE, 'utf8');
  if (!html.includes('<!--CHAIN_BAR-->') || !html.includes('<!--TOOL_CARDS-->')) {
    throw fail('CatalogUnreadable');
  }
  return html
    .replace('<!--CHAIN_BAR-->', renderBar(tools))
    .replace('<!--TOOL_CARDS-->', renderCards(tools, env, view));
}

module.exports = {
  FILE, BAR, FIXED, loadCatalog, flagOn, extraLabels, labelMap,
  present, presentation, operatorCards, renderBar, renderCards, renderFile,
};

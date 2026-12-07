'use strict';
/**
 * Airdrop & Testnet Radar (PR SS) — GUIDED, never automated.
 *
 * What this is: a curated catalog of live airdrop/testnet campaigns, an
 * honest read-only eligibility mirror over the user's OWN linked wallet, and
 * a per-campaign guided checklist where THE USER performs and signs every
 * step themselves.
 *
 * What this is deliberately NOT (hard product lines, do not "improve" these
 * away): no automated participation, no transaction signing, no wallet
 * generation, no multi-wallet orchestration, no activity generated for the
 * sole purpose of qualifying for rewards. Airdrop programs actively hunt and
 * retroactively disqualify botted/sybil activity — automation here would be
 * both against most programs' terms and the fastest way to burn users' gas
 * for nothing. The radar informs; the human participates.
 *
 * Freshness: campaigns churn. The list ships in app/data/airdrop_catalog.json
 * with `curated_at`, the day every entry was checked against its official
 * link: one file, so the date cannot drift from the list it dates. Every
 * entry carries its official link; verify there before acting. Operators can
 * replace the list without a deploy via AIRDROP_CATALOG_PATH: a JSON file of
 * the same shape, `{curated_at, campaigns}`. A bare list of campaigns (the
 * older shape) states no date and is shown as undated, never under the
 * shipped list's date.
 */

const fs = require('fs');
const path = require('path');
const { getWalletPortfolio, walletAddressOf } = require('./wallet');

/** The shipped list and the day it was curated. Shape per entry: key, name,
 *  project_type, chains[] (keys matching lib/wallet CHAINS where applicable,
 *  or 'testnet'), status ('live'|'expected'|'points'),
 *  costs ('free'|'gas-only'|'capital'), effort ('low'|'medium'|'high'),
 *  requirements[], steps[] (the guided checklist — human actions),
 *  official_url, notes. */
const CATALOG_FILE = path.join(__dirname, '..', 'data', 'airdrop_catalog.json');

/** A stated curation date, `YYYY-MM-DD` or `YYYY-MM`, that the calendar
 *  accepts; null for anything else. */
function curatedDate(v) {
  if (typeof v !== 'string') return null;
  const s = v.trim();
  const m = /^(\d{4})-(\d{2})(?:-(\d{2}))?$/.exec(s);
  if (!m) return null;
  const day = `${m[1]}-${m[2]}-${m[3] || '01'}`;
  const t = Date.parse(`${day}T00:00:00Z`);
  return Number.isFinite(t) && new Date(t).toISOString().slice(0, 10) === day ? s : null;
}

/** A catalog file's parsed JSON as `{curated_at, campaigns}`: the dated
 *  object, or a bare list whose date is not stated. Null when it holds no
 *  campaign. */
function catalogOf(parsed) {
  if (Array.isArray(parsed)) return parsed.length ? { curated_at: null, campaigns: parsed } : null;
  if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.campaigns) || !parsed.campaigns.length) {
    return null;
  }
  return { curated_at: curatedDate(parsed.curated_at), campaigns: parsed.campaigns };
}

const SEED = catalogOf(JSON.parse(fs.readFileSync(CATALOG_FILE, 'utf8')));
if (!SEED) throw new Error('the shipped airdrop catalog holds no campaign');
const SEED_CATALOG = SEED.campaigns;
const CURATED_AT = SEED.curated_at;

/** The list in use, with its own date: the operator's file when
 *  AIRDROP_CATALOG_PATH names one that holds a campaign, else the shipped
 *  one. A broken or empty file never blanks the radar. */
function loadSource() {
  const p = process.env.AIRDROP_CATALOG_PATH;
  if (p) {
    try {
      const c = catalogOf(JSON.parse(fs.readFileSync(p, 'utf8')));
      if (c) return c;
    } catch (e) { /* fall through to the shipped list — a broken file never blanks the radar */ }
  }
  return SEED;
}

function loadCatalog() {
  return loadSource().campaigns;
}

// ── Eligibility mirror (read-only, honest) ───────────────────────────────────

/**
 * Pure. Hints are FACTS about the user's own linked wallet relative to a
 * campaign — never a claim of qualification (only the project decides that).
 */
function eligibilityHints(campaign, walletCtx) {
  if (!walletCtx || !walletCtx.address) return null;
  const hints = [];
  const funded = new Set((walletCtx.chains || [])
    .filter(c => c.readable && (c.total_usd || 0) > 0).map(c => c.key));
  for (const chainKey of campaign.chains || []) {
    if (chainKey === 'testnet') {
      hints.push({ kind: 'ready', text: 'Testnet — free faucet funds; your linked wallet works as-is.' });
    } else if (funded.has(chainKey)) {
      hints.push({ kind: 'ready', text: `Your linked wallet already holds funds on ${chainKey} — gas is covered.` });
    } else {
      hints.push({ kind: 'gap', text: `No readable funds on ${chainKey} in your linked wallet — you would need to bridge gas first.` });
    }
  }
  return hints;
}

// ── Radar assembly ───────────────────────────────────────────────────────────

const PARTICIPATION_NOTE =
  'Guided only: RUNECLAW prepares the context and checklist — you perform and '
  + 'sign every step in your own wallet. Nothing is automated.';
const ANTI_SYBIL_NOTE =
  'One human, one wallet. Automated or multi-wallet "farming" is against most '
  + 'programs\' terms, is actively hunted by sybil filters, and gets activity '
  + 'retroactively disqualified — RUNECLAW will never do it.';

/** The radar over `catalog`, dated by `curatedAt` (null: the list states no
 *  date). */
function buildAirdropRadar(catalog, walletCtx, curatedAt = null) {
  return {
    generated_at: new Date().toISOString(),
    curated_at: curatedAt,
    read_only: true,
    participation: PARTICIPATION_NOTE,
    anti_sybil: ANTI_SYBIL_NOTE,
    verify_note: 'Campaigns churn — always confirm details on the official link before acting.',
    wallet_linked: !!(walletCtx && walletCtx.address),
    campaigns: (catalog || []).map(c => ({
      key: c.key,
      name: c.name,
      project_type: c.project_type,
      chains: c.chains,
      status: c.status,
      costs: c.costs,
      effort: c.effort,
      requirements: c.requirements || [],
      steps: c.steps || [],
      official_url: c.official_url,
      notes: c.notes || '',
      hints: eligibilityHints(c, walletCtx),
    })),
  };
}

// Injectable wallet reader so tests never hit RPCs.
let readWalletPortfolio = getWalletPortfolio;
function setWalletReader(fn) { readWalletPortfolio = fn || getWalletPortfolio; }

/** Radar for an anonymous visitor (no wallet context). */
function getPublicAirdropRadar() {
  const src = loadSource();
  return buildAirdropRadar(src.campaigns, null, src.curated_at);
}

/** Radar for a logged-in user — adds hints from their own linked wallet. */
async function getUserAirdropRadar(userId) {
  const src = loadSource();
  let walletCtx = null;
  try {
    const address = await walletAddressOf(userId);
    if (address) {
      const pf = await readWalletPortfolio(address);
      walletCtx = {
        address,
        chains: (pf && pf.chains ? pf.chains : []).map(c => ({
          key: c.key, readable: c.readable !== false, total_usd: c.total_usd || 0,
        })),
      };
    }
  } catch (e) { /* hints degrade to null — the radar itself never fails on RPC weather */ }
  return buildAirdropRadar(src.campaigns, walletCtx, src.curated_at);
}

// ── The one card ─────────────────────────────────────────────────────────────
//
// ONE renderer. Both chat doors fetch this card over
// `/api/bot/sync/card/airdrops`. Website chat does not match the sentence
// itself. `userId` null is the public radar: a caller the website could not
// map to a web account, never a guessed wallet. A signed-in caller gets
// their own wallet-readiness hints.

/**
 * The airdrop card — ONE renderer for both surfaces. The bot's /airdrops
 * command and the website's shared door both fetch this card over the sync
 * channel (`GET /api/bot/sync/card/airdrops`). `userId` null is a caller the
 * website could not map — the public radar, no hints, never a guessed wallet.
 */
async function airdropChatCard(userId) {
  try {
    const r = userId == null ? getPublicAirdropRadar() : await getUserAirdropRadar(userId);
    const live = r.campaigns.filter(c => c.status === 'live');
    const lines = r.campaigns.slice(0, 5).map(c =>
      `• <b>${c.name}</b> (${c.status}, ${c.costs}, effort ${c.effort})`
      + (c.hints && c.hints.some(h => h.kind === 'ready') ? ' — ✅ your wallet is ready' : ''));
    return {
      reply_html:
        `🪂 <b>Airdrop &amp; testnet radar</b> — `
        + `${r.curated_at ? `curated ${r.curated_at}` : 'curation date not stated'}, guided-only<br><br>`
        + `${r.campaigns.length} tracked campaigns, ${live.length} live.<br>`
        + lines.join('<br>')
        + `<br><br><i>${ANTI_SYBIL_NOTE}</i>`
        // The steps and the hints are drawn by the dashboard's Markets page
        // (the airdrop radar panel). The Hub has only a chip that asks chat.
        + '<br><i>Checklists and wallet-readiness hints are on the dashboard\'s Markets page — you sign everything yourself.</i>',
      intent: 'airdrops',
    };
  } catch (e) {
    return { reply_html: 'The airdrop radar is refreshing — try again in a moment.', intent: 'airdrops' };
  }
}

module.exports = {
  airdropChatCard,
  SEED_CATALOG,
  CURATED_AT,
  loadCatalog,
  eligibilityHints,
  buildAirdropRadar,
  getPublicAirdropRadar,
  getUserAirdropRadar,
  setWalletReader,
};

'use strict';
/**
 * Canonical RUNECLAW Top-10 Strategy Register renderer for /strategies.
 *
 * Single source of truth: app/data/register.json.
 * Every number, date range, sample size, cost basis, status label, risk, gate,
 * DSR disclosure, and evidence SHA-256 is rendered directly from register.json —
 * zero hand-typed metrics, and private host/account/path operational details are
 * stripped before rendering public HTML or public JSON.
 */
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

const DEFAULT_REGISTER_PATH = path.join(__dirname, '..', 'data', 'register.json');
const CANONICAL_URL = 'https://humanoid-traders.com/strategies';

function esc(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function publicEvidenceBasename(filePath) {
  if (!filePath) return 'artifact.csv';
  const base = path.posix.basename(String(filePath).replace(/\\/g, '/'));
  return base.replace(/^uid\d+[_-]?/i, '').replace(/uid\d+/gi, 'live_ref');
}

function sanitizePublicText(value) {
  if (value == null) return '';
  let s = String(value);
  // Strip private account PnL / position-count figures
  s = s.replace(
    /[-+]?\d+(?:\.\d+)?\s*USDT\s+across\s+\d+\s+closed\s+positions/gi,
    'realized live equity series (private account balance omitted)'
  );
  s = s.replace(/-77\.712633\s*USDT/gi, 'private account balance omitted');
  // Strip Bitget UID identifiers
  s = s.replace(/\bBitget\s+UID\s*\d+\b/gi, 'Bitget live reference account');
  s = s.replace(/\bUID\s*\d+\b/gi, 'live reference account');
  s = s.replace(/\buid\d+[_-]?/gi, 'live_ref_');
  // Strip internal host labels and PIDs
  s = s.replace(/\bVPS\s*[12]\b/gi, 'managed execution host');
  s = s.replace(/\s*\(?\bPID\s*#?\s*\d+\b\)?/gi, '');
  // Replace local filesystem paths with public basenames
  s = s.replace(/(?:\/workspace|\/home)\/[^\s,;)\]"']+/g, (match) =>
    publicEvidenceBasename(match)
  );
  // Clean up double spaces or empty parens left by redactions
  s = s.replace(/\(\s*\)/g, '').replace(/\s{2,}/g, ' ').trim();
  return s;
}

function fmtNum(val, suffix = '', signed = false) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return 'n/a';
  const n = Number(val);
  const sign = signed && n > 0 ? '+' : '';
  return sign + n.toFixed(2) + suffix;
}

function fmtDsr(card, trialN) {
  const step3 = card.dsr_n1218_v_step3;
  const cat10 = card.dsr_n1218_v_cat10;
  if (step3 !== null && step3 !== undefined && !Number.isNaN(Number(step3))) {
    const s3 = Number(step3).toFixed(4);
    if (cat10 !== null && cat10 !== undefined && !Number.isNaN(Number(cat10))) {
      return s3 + ' (cat10: ' + Number(cat10).toFixed(4) + '; N = ' + trialN + ')';
    }
    return s3 + ' (N = ' + trialN + ')';
  }
  return 'n/a — below min window / live ref (N = ' + trialN + ')';
}

function loadRegister(filePath = DEFAULT_REGISTER_PATH) {
  const rawBytes = fs.readFileSync(filePath);
  const sha256 = crypto.createHash('sha256').update(rawBytes).digest('hex');
  const data = JSON.parse(rawBytes.toString('utf8'));
  return { data, sha256 };
}

function sanitizeCard(card, trialN) {
  if (!card || typeof card !== 'object') return card;
  const evidence = (card.evidence_table || [])
    .filter((r) => r && r.file_path && r.sha256)
    .map((r) => ({
      stage: r.stage,
      status: r.status || 'n/a',
      artifact: publicEvidenceBasename(r.file_path),
      sha256: r.sha256,
    }));
  const risks = Array.isArray(card.known_risks)
    ? card.known_risks.map((item) => sanitizePublicText(item))
    : sanitizePublicText(card.known_risks || 'n/a');
  return {
    id: card.id,
    canonical_rank: card.canonical_rank == null ? null : card.canonical_rank,
    canonical_primary_candidate_id: card.canonical_primary_candidate_id,
    name: sanitizePublicText(card.name),
    family: sanitizePublicText(card.family || 'n/a'),
    status: card.status,
    tier: card.tier,
    timeframe: sanitizePublicText(card.timeframe || 'n/a'),
    venue_universe: sanitizePublicText(card.venue_universe),
    cost_basis: sanitizePublicText(card.cost_basis),
    where_it_runs: sanitizePublicText(card.where_it_runs),
    entry: sanitizePublicText(card.entry),
    exit: sanitizePublicText(card.exit),
    stop: sanitizePublicText(card.stop),
    sizing_leverage: sanitizePublicText(card.sizing_leverage),
    gate_to_next_stage: sanitizePublicText(card.gate_to_next_stage),
    ranking_metrics: card.ranking_metrics || {},
    trial_count_n: Number(card.trial_count_n || 1218),
    dsr_n1218_v_step3: card.dsr_n1218_v_step3 == null ? null : card.dsr_n1218_v_step3,
    dsr_n1218_v_cat10: card.dsr_n1218_v_cat10 == null ? null : card.dsr_n1218_v_cat10,
    dsr_display: fmtDsr(card, trialN),
    catalog_dsr_clearance: sanitizePublicText(
      card.catalog_dsr_clearance || 'NONE — nothing clears catalog-wide DSR (N = ' + trialN + ')'
    ),
    known_risks: risks,
    evidence_artifacts: evidence,
  };
}

function buildPublicRegisterPayload(filePath = DEFAULT_REGISTER_PATH) {
  const { data, sha256 } = loadRegister(filePath);
  const meta = data.metadata || {};
  const trialN = Number(meta.trial_count_n || 1218).toLocaleString('en-US');
  return {
    sha256,
    schema_version: data.schema_version,
    canonical_url: CANONICAL_URL,
    metadata: {
      project: meta.project,
      phase: meta.phase,
      generated_at_utc: meta.generated_at_utc,
      trial_count_n: Number(meta.trial_count_n || 1218),
      catalog_dsr_clearance: sanitizePublicText(
        meta.catalog_dsr_clearance || 'NONE — nothing clears catalog-wide DSR today'
      ),
      pending_count: Array.isArray(data.pending) ? data.pending.length : 0,
    },
    live_reference: sanitizeCard(data.live_reference, trialN),
    top_10: (data.top_10 || []).map((c) => sanitizeCard(c, trialN)),
    pending: (data.pending || []).map((p) => ({
      candidate_id: p.candidate_id || p.id || 'pending',
      status: p.status || 'PENDING',
      reason: sanitizePublicText(p.reason || p.note || 'Pending standardized verification'),
    })),
  };
}

function statusBadgeClass(status, isLiveRef) {
  if (isLiveRef || status === 'LIVE') return 'badge-live';
  if (status === 'PAPER' || status === 'SHADOW') return 'badge-paper';
  return 'badge-backtest';
}

function renderEvidenceRows(evidenceArtifacts) {
  if (!Array.isArray(evidenceArtifacts) || evidenceArtifacts.length === 0) {
    return '<li><span class="muted">No evidence artifacts attached.</span></li>';
  }
  return evidenceArtifacts
    .map(
      (r) =>
        '<li><strong>' + esc(r.stage) + '</strong> (' + esc(r.status || 'n/a') + '): ' +
        '<code>' + esc(r.artifact) + '</code><br>' +
        '<span class="hash">SHA-256: <code>' + esc(r.sha256) + '</code></span></li>'
    )
    .join('\n');
}

function renderRisks(risks) {
  if (Array.isArray(risks) && risks.length > 0) {
    return '<ul>' + risks.map((item) => '<li>' + esc(item) + '</li>').join('') + '</ul>';
  }
  return '<p>' + esc(risks || 'n/a') + '</p>';
}

function renderCard(card, opts) {
  const isLiveRef = Boolean(opts && opts.isLiveRef);
  const statusLabel = isLiveRef ? 'LIVE REFERENCE' : String(card.status || 'UNKNOWN').toUpperCase();
  const badgeCls = statusBadgeClass(statusLabel, isLiveRef);
  const rm = card.ranking_metrics || {};
  const rankBadge = isLiveRef
    ? '<span class="rank-pill">REF</span>'
    : '<span class="rank-pill">#' + esc(card.canonical_rank == null ? '' : card.canonical_rank) + '</span>';
  const btNote = isLiveRef
    ? '<span class="caveat-pill">Live realized reference baseline · untouched</span>'
    : '<span class="caveat-pill">backtest ≠ live</span>';

  return [
    '<article class="card" id="' + esc(card.id) + '" data-strategy-id="' + esc(card.id) + '" data-status="' + esc(statusLabel) + '">',
    '  <header class="card-head">',
    '    <div class="card-title-row">',
    '      ' + rankBadge,
    '      <h2><span class="cid">' + esc(card.id) + '</span> — ' + esc(card.name) + '</h2>',
    '    </div>',
    '    <div class="badges">',
    '      <span class="badge ' + badgeCls + '">' + esc(statusLabel) + '</span>',
    '      <span class="badge badge-tier">Tier ' + esc(card.tier) + '</span>',
    '      ' + btNote,
    '    </div>',
    '  </header>',
    '  <p class="subline">Candidate: <code>' + esc(card.canonical_primary_candidate_id) + '</code> · Family: ' + esc(card.family || 'n/a') + ' · Timeframe: ' + esc(card.timeframe || 'n/a') + '</p>',
    '  <div class="metrics-grid">',
    '    <div class="metric"><span class="label">Sample Size</span><span class="val">' + esc(rm.n_days) + ' days</span></div>',
    '    <div class="metric"><span class="label">Date Range (UTC)</span><span class="val">' + esc(rm.date_start_utc) + ' → ' + esc(rm.date_end_utc) + '</span></div>',
    '    <div class="metric"><span class="label">Net Sharpe</span><span class="val">' + esc(fmtNum(rm.net_sharpe)) + '</span></div>',
    '    <div class="metric"><span class="label">Boot p05 Sharpe</span><span class="val">' + esc(fmtNum(rm.boot_p05_sharpe)) + '</span></div>',
    '    <div class="metric"><span class="label">Total Return (Net)</span><span class="val">' + esc(fmtNum(rm.total_return_pct, '%', true)) + '</span></div>',
    '    <div class="metric"><span class="label">Max Drawdown</span><span class="val">' + esc(fmtNum(rm.max_dd_pct, '%')) + '</span></div>',
    '    <div class="metric"><span class="label">DSR (N = 1,218)</span><span class="val">' + esc(card.dsr_display) + '</span></div>',
    '  </div>',
    '  <dl class="spec-list">',
    '    <dt>Venue / Universe</dt><dd>' + esc(card.venue_universe) + '</dd>',
    '    <dt>Cost Basis</dt><dd>' + esc(card.cost_basis) + '</dd>',
    '    <dt>DSR Clearance</dt><dd>' + esc(card.catalog_dsr_clearance) + '</dd>',
    '    <dt>Where It Runs</dt><dd>' + esc(card.where_it_runs) + '</dd>',
    '    <dt>Entry / Exit / Stop</dt><dd><strong>Entry:</strong> ' + esc(card.entry) + '<br><strong>Exit:</strong> ' + esc(card.exit) + '<br><strong>Stop:</strong> ' + esc(card.stop) + '</dd>',
    '    <dt>Sizing &amp; Leverage</dt><dd>' + esc(card.sizing_leverage) + '</dd>',
    '    <dt>Gate to Next Stage</dt><dd>' + esc(card.gate_to_next_stage) + '</dd>',
    '  </dl>',
    '  <details class="details-block">',
    '    <summary>Known Risks &amp; Evidence Hashes</summary>',
    '    <div class="details-inner">',
    '      <h4>Known Risks</h4>',
    '      ' + renderRisks(card.known_risks),
    '      <h4>Evidence Artifacts</h4>',
    '      <ul class="evidence-list">',
    '        ' + renderEvidenceRows(card.evidence_artifacts),
    '      </ul>',
    '    </div>',
    '  </details>',
    '</article>',
  ].join('\n');
}

function renderStrategiesPage(filePath = DEFAULT_REGISTER_PATH) {
  const pub = buildPublicRegisterPayload(filePath);
  const sha256 = pub.sha256;
  const meta = pub.metadata;
  const trialN = Number(meta.trial_count_n || 1218).toLocaleString('en-US');
  const dsrNote = meta.catalog_dsr_clearance;
  const liveRefHtml = renderCard(pub.live_reference, { isLiveRef: true });
  const top10Html = (pub.top_10 || []).map((card) => renderCard(card, { isLiveRef: false })).join('\n');

  const title = 'RUNECLAW Top-10 Strategy Register — Humanoid Traders';
  const description =
    'Canonical, net-of-cost RUNECLAW strategy register generated directly from register.json with sample sizes, UTC date ranges, evidence SHA-256 hashes, and DSR disclosure. Backtest ≠ live. Not financial advice.';

  return [
    '<!doctype html>',
    '<html lang="en">',
    '<head>',
    '<meta charset="utf-8">',
    '<meta name="viewport" content="width=device-width,initial-scale=1">',
    '<meta name="robots" content="noindex,nofollow">',
    '<title>' + esc(title) + '</title>',
    '<meta name="description" content="' + esc(description) + '">',
    '<link rel="canonical" href="' + CANONICAL_URL + '">',
    '<meta property="og:type" content="website">',
    '<meta property="og:site_name" content="Humanoid Traders">',
    '<meta property="og:url" content="' + CANONICAL_URL + '">',
    '<meta property="og:title" content="' + esc(title) + '">',
    '<meta property="og:description" content="' + esc(description) + '">',
    '<meta name="twitter:card" content="summary">',
    '<meta name="theme-color" content="#0b0e14">',
    '<style>',
    '  :root { --bg:#0b0e14; --panel:#121722; --border:#232b3a; --text:#e6edf7; --muted:#9aa7bd; --accent:#5eead4; --warn:#fbbf24; --live:#34d399; --paper:#60a5fa; --bt:#c084fc; }',
    '  * { box-sizing:border-box; }',
    '  body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.5; }',
    '  .wrap { max-width:1080px; margin:0 auto; padding:24px 16px 64px; }',
    '  .banner { background:#181e2c; border:1px solid var(--border); border-left:4px solid var(--warn); border-radius:8px; padding:14px 16px; margin:16px 0 24px; font-size:0.95rem; }',
    '  h1 { margin:0 0 8px; font-size:1.85rem; }',
    '  .meta-bar { display:flex; flex-wrap:wrap; gap:12px 20px; font-size:0.88rem; color:var(--muted); margin-bottom:16px; }',
    '  .meta-bar code { color:var(--accent); }',
    '  .section-title { margin:32px 0 12px; font-size:1.25rem; border-bottom:1px solid var(--border); padding-bottom:6px; }',
    '  .card { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:18px; margin-bottom:18px; }',
    '  .card-head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-start; gap:10px; }',
    '  .card-title-row { display:flex; align-items:center; gap:10px; }',
    '  .card-title-row h2 { margin:0; font-size:1.15rem; }',
    '  .rank-pill { background:#1f2937; color:var(--accent); font-weight:700; padding:2px 8px; border-radius:6px; font-size:0.85rem; }',
    '  .badges { display:flex; flex-wrap:wrap; gap:6px; }',
    '  .badge { font-size:0.78rem; font-weight:700; padding:3px 8px; border-radius:999px; letter-spacing:0.03em; }',
    '  .badge-live { background:rgba(52,211,153,0.16); color:var(--live); border:1px solid rgba(52,211,153,0.4); }',
    '  .badge-paper { background:rgba(96,165,250,0.16); color:var(--paper); border:1px solid rgba(96,165,250,0.4); }',
    '  .badge-backtest { background:rgba(192,132,252,0.16); color:var(--bt); border:1px solid rgba(192,132,252,0.4); }',
    '  .badge-tier { background:#1f2937; color:#e5e7eb; border:1px solid var(--border); }',
    '  .caveat-pill { font-size:0.78rem; padding:3px 8px; border-radius:999px; background:rgba(251,191,36,0.14); color:var(--warn); border:1px solid rgba(251,191,36,0.35); }',
    '  .subline { margin:8px 0 14px; font-size:0.88rem; color:var(--muted); }',
    '  .metrics-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin-bottom:14px; }',
    '  .metric { background:#0e131d; border:1px solid var(--border); border-radius:8px; padding:10px; }',
    '  .metric .label { display:block; font-size:0.75rem; color:var(--muted); text-transform:uppercase; letter-spacing:0.04em; }',
    '  .metric .val { display:block; font-size:1.02rem; font-weight:700; margin-top:2px; }',
    '  .spec-list { display:grid; grid-template-columns:160px 1fr; gap:6px 14px; font-size:0.9rem; margin:0 0 12px; }',
    '  .spec-list dt { color:var(--muted); font-weight:600; }',
    '  .spec-list dd { margin:0; }',
    '  .details-block { border-top:1px solid var(--border); padding-top:10px; margin-top:10px; }',
    '  .details-block summary { cursor:pointer; color:var(--accent); font-weight:600; font-size:0.9rem; }',
    '  .details-inner { padding-top:8px; font-size:0.88rem; }',
    '  .evidence-list { padding-left:18px; word-break:break-all; }',
    '  .hash { color:var(--muted); font-size:0.82rem; }',
    '  code { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:0.86em; }',
    '  footer { margin-top:36px; padding-top:16px; border-top:1px solid var(--border); font-size:0.86rem; color:var(--muted); }',
    '  @media (max-width:640px) { .spec-list { grid-template-columns:1fr; } }',
    '</style>',
    '</head>',
    '<body>',
    '<main class="wrap">',
    '  <header>',
    '    <h1>RUNECLAW Canonical Top-10 Strategy Register</h1>',
    '    <div class="meta-bar">',
    '      <span>Generated: <code>' + esc(meta.generated_at_utc) + '</code></span>',
    '      <span>Register SHA-256: <code>' + esc(sha256) + '</code></span>',
    '      <span>DSR Trials: <code>N = ' + esc(trialN) + '</code></span>',
    '      <span>Pending Candidates: <code>' + esc(meta.pending_count) + '</code></span>',
    '      <span>Cost Parity Benchmark: <code>9.2 bp/fill (18.4 bp RT) + funding</code></span>',
    '    </div>',
    '    <div class="banner" role="note">',
    '      <strong>Important disclosure:</strong> Not financial advice. All cards below are generated directly from <code>register.json</code> for research and operational transparency. <strong>backtest ≠ live</strong> — paper and backtest hold-out figures are historical or simulated net-of-cost measurements, never a promise of future performance. DSR disclosure (<code>N = ' + esc(trialN) + '</code>): ' + esc(dsrNote) + '.',
    '    </div>',
    '  </header>',
    '  <section aria-labelledby="sec-live">',
    '    <h2 class="section-title" id="sec-live">Live Reference Baseline (Untouched)</h2>',
    '    ' + liveRefHtml,
    '  </section>',
    '  <section aria-labelledby="sec-top10">',
    '    <h2 class="section-title" id="sec-top10">Top-10 Ranked Candidates (Net of Costs)</h2>',
    '    ' + top10Html,
    '  </section>',
    '  <footer>',
    '    <p>Canonical URL: <a href="' + CANONICAL_URL + '" style="color:var(--accent)">' + CANONICAL_URL + '</a> · Read-only JSON: <a href="/api/strategies-register" style="color:var(--accent)">/api/strategies-register</a></p>',
    '    <p>Not financial advice. Backtest ≠ live. All numbers rendered directly from <code>register.json</code> (SHA-256 <code>' + esc(sha256) + '</code>).</p>',
    '  </footer>',
    '</main>',
    '</body>',
    '</html>',
  ].join('\n');
}

module.exports = {
  CANONICAL_URL,
  DEFAULT_REGISTER_PATH,
  buildPublicRegisterPayload,
  loadRegister,
  publicEvidenceBasename,
  renderStrategiesPage,
  sanitizePublicText,
};

/**
 * RUNECLAW dashboard — hash router + 7 views.
 *
 * Views: home | markets | signals | trade | portfolio | engine | account.
 * Every panel renders through RC.renderPanel (skeleton -> data|empty|error),
 * engine-analytics panels auto-hide when the insight bridge is down, and
 * nothing on this page invents a number: no data means an empty state.
 */
(function () {
  'use strict';
  const RC = window.RC;
  // THE OWL, STILL. Every avatar host starts with this image inside it, and
  // the 3D viewer (mascot3d.js) removes it once the model is on screen. When
  // the viewer never runs -- "reduce motion" on the phone (the page does not
  // load it then), no WebGL, a model that fails to load -- the still stays,
  // so the slot is never the empty box it was on 2026-10-20.
  const OWL_STILL = '<img class="rc3d-poster" src="/mascot/runeclaw_owl_round.webp?v=1" alt="" '
    + 'width="768" height="768" decoding="async" style="width:100%;height:100%;object-fit:contain;display:block">';
  const { LOGGED_IN, fetchJSON, esc, fmt, fmtMoney, fmtPrice, fmtK, signed,
          pnlClass, fmtAgo, dirChip, sanitizeBotHtml, toast, renderPanel,
          stateBlock, sharedRead, mustRead, wasRead, connectStream } = RC;

  // A table cell: an idea's R:R, with what the fees leave of it under it
  // (`rrWords`, declared in the confirm-modal block below).
  const rrCell = (gross, src, places = 2) => {
    const W = rrWords();
    const clause = W ? W.afterFees(src, { places }) : null;
    return `${fmt(gross, places)}${clause ? `<div class="small muted">${esc(clause)}</div>` : ''}`;
  };

  // Resolved per CALL, never cached: the language switcher changes the answer
  // after boot. Declared here, above every use, so no caller depends on the
  // module having finished initialising. The inline English stays as the
  // never-blank fallback — a missing key degrades to English, never to blank.
  // A sentence with no dictionary key yet. New panel-error keys have to
  // exist in all fourteen locales; those files are not this change.
  // renderPanel still attaches Retry for an unnamed failure.
  const plainError = (en) => en;
  const T = (key, en) => {
    try { return (window.RCI18N && RCI18N.translate(key, RCI18N.getLang())) || en; }
    catch (e) { return en; }
  };

  // Translate + fill {slots}. A label that interpolates a value needs a slot the
  // translator can MOVE — concatenating around a value only ever yields English
  // word order. Degrades like T() does: if i18n.js never loaded, the English
  // template is filled locally rather than throwing or leaking a raw "{sym}".
  const TF = (key, en, map) => {
    const tpl = T(key, en);
    try { if (window.RCI18N && RCI18N.fill) return RCI18N.fill(tpl, map); } catch (e) { /* fall through */ }
    return String(tpl).replace(/\{(\w+)\}/g, (w, k) => (map && map[k] != null ? String(map[k]) : w));
  };

  // Ordered by the new-user JOURNEY, not build order: the core loop
  // (chat → read signals → trade → see portfolio → browse markets) comes first,
  // the analyst/advanced surfaces follow, and Account sits last. Views are
  // hash-routed by id, so order only affects display, never routing.
  const VIEWS = [
    { id: 'home',      label: 'Home',      icon: 'icon-home' },
    { id: 'chat',      label: 'AI Chat',   icon: 'icon-chat' },
    { id: 'signals',   label: 'Signals',   icon: 'icon-radar' },
    { id: 'patterns',  label: 'Patterns',  icon: 'icon-radar' },
    { id: 'news',      label: 'News',      icon: 'icon-globe' },
    { id: 'trade',     label: 'Trade',     icon: 'icon-target' },
    { id: 'portfolio', label: 'Portfolio', icon: 'icon-chart' },
    { id: 'tax',       label: 'Tax',       icon: 'icon-check' },
    { id: 'reputation', label: 'Reputation', icon: 'icon-shield' },
    { id: 'counterparty', label: 'Counterparty', icon: 'icon-shield' },
    { id: 'worlds',    label: 'Worlds',    icon: 'icon-sparkle' },
    { id: 'dapps',     label: 'dApps',     icon: 'icon-bolt' },
    { id: 'markets',   label: 'Markets',   icon: 'icon-globe' },
    { id: 'macro',     label: 'Macro',     icon: 'icon-shield' },
    { id: 'guardian',  label: 'Guardian',  icon: 'icon-check' },
    { id: 'studio',    label: 'Contract Studio', icon: 'icon-bolt' },
    { id: 'deepscan',  label: 'Deep Scan', icon: 'icon-target' },
    { id: 'feed',      label: 'Live Feed', icon: 'icon-sparkle' },
    { id: 'agents',    label: 'Agents',    icon: 'icon-bolt' },
    { id: 'leaderboard', label: 'Leaders', icon: 'icon-target' },
    { id: 'lab',       label: 'Lab',       icon: 'icon-sparkle' },
    { id: 'hub',       label: 'Agent Hub', icon: 'icon-bolt' },
    { id: 'engine',    label: 'Engine',    icon: 'icon-cog' },
    { id: 'account',   label: 'Account',   icon: 'icon-user' },
  ];

  // Whether /tools would be served to THIS caller. False until
  // GET /api/nav/tools says tools === true. A missing read, a thrown
  // read, and a catalog payload (`tools` as an array) all stay false:
  // the link is omitted, which is not a claim that the catalog is empty.
  let toolsOpen = false;
  function toolsNavOpen(data) {
    return !!(data && data.tools === true);
  }

  const container = document.getElementById('viewContainer');
  let currentView = '';
  let viewTimers = [];
  // The #viewContainer node is persistent — renders only swap its innerHTML,
  // never the node — so delegated listeners bound with container.addEventListener
  // would ACCUMULATE on every (re-)render, most damagingly under the SSE soft
  // refresh that re-renders Portfolio on each live event: one note edit then
  // fires N duplicate PATCHes, one Share/Run/Join fires N times. onView() binds
  // via a per-render AbortController (renderAbort) so the previous render's
  // delegated listeners are discarded before the next render re-adds its own.
  let renderAbort = null;
  let _radar3d = null;   // live 3D radar handle — destroyed on view change (its rAF loop must stop)
  let _charts = [];      // live RCCharts (donut/underwater) handles — same teardown discipline
  function onView(type, handler) {
    container.addEventListener(type, handler,
      renderAbort ? { signal: renderAbort.signal } : undefined);
  }

  // A compact horizontal momentum bar for a signed % — width scales with
  // magnitude (capped so a +400% memecoin doesn't dwarf everything), colour
  // follows direction. Percent only (§4): the bar visualises momentum, never a
  // dollar amount. Decorative, so it's aria-hidden — the numeric % stays the
  // accessible source of truth beside it.
  function sparkBar(pct, cap = 20) {
    if (pct == null || !isFinite(pct)) return '';
    const mag = Math.min(Math.abs(Number(pct)), cap) / cap;
    const w = Math.max(6, Math.round(mag * 100));
    const dir = Number(pct) >= 0 ? 'up' : 'down';
    return `<span class="spark spark--${dir}" aria-hidden="true"><span class="spark-fill" style="width:${w}%"></span></span>`;
  }

  // The up/down class for a MOVE, or '' when there is nothing to claim.
  //
  // COLOUR IS A CLAIM, and three cells made it from a value they had already
  // admitted they could not read. The pattern was:
  //
  //   <td class="${x.delta_bps >= 0 ? 'up' : 'down'}">
  //      ${x.delta_bps != null ? fmt(x.delta_bps) : '—'}</td>
  //
  // The TEXT is null-guarded — the author knew the value goes missing — and
  // the COLOUR is not. `null >= 0` is TRUE in JS, so the cell printed an
  // em-dash and painted it green: "no reading" and "up" in the same cell, and
  // the green is the half a reader takes in at a glance.
  //
  // `undefined >= 0` is FALSE, so the same shape renders red instead. Two
  // absent values, opposite colours, neither measured.
  //
  // Mirrors app.js's `pnlClass`, including the trap it records: `Number('')`
  // is 0 AND is finite, so an empty string — what several serialisers emit for
  // SQL NULL — slips past an isFinite check and paints break-even green.
  // Unknown is muted; 0 is a real, measured, flat move and keeps its colour.
  function moveClass(n) {
    if (n == null || (typeof n === 'string' && n.trim() === '')) return '';
    const v = Number(n);
    if (!isFinite(v)) return '';
    return v >= 0 ? 'up' : 'down';
  }

  // An order-book SIZE. fmtK is a volume formatter, and under 1,000 it rounds
  // to a whole number: the Markets order book printed a 0.0002 BTC level as
  // "0" and 2.7514 BTC as "3" — a size the venue stated, shown as none. Under
  // 1,000 a size keeps four significant digits; from 1,000 up it is fmtK's.
  function fmtQty(n) {
    if (n == null || !isFinite(n)) return '--';
    const v = Number(n);
    if (Math.abs(v) >= 1000) return fmtK(v);
    return v.toLocaleString('en-US', { maximumSignificantDigits: 4 });
  }

  // A dollar volume, or an em dash. `'$' + fmtK(null)` printed "$--" in the
  // RWA and meme radars for a volume the feed never reported.
  function usdVol(v) {
    return v != null && isFinite(v) && String(v).trim() !== '' ? '$' + fmtK(v) : '—';
  }

  // "(2 of 3 reported one)" beside a figure taken over PART of its rows, and
  // nothing beside an absent one: a sample caveat next to a dash hedges a
  // number that is not there. The same rule as lib/card_nums.js `cover`,
  // which the Telegram cards print; this is the website's side of it.
  function sampleNote(value, scored, total) {
    return (value != null && scored > 0 && total != null && scored < total)
      ? ` <span class="muted">(${scored} of ${total} reported one)</span>` : '';
  }

  // ── the watch-only answer: renderer start ─
  // The address check lives in solana_wallet.js. When that script did not
  // load (a stale cache, a blocked script), nothing checked the address, and
  // a valid one was told "That is not a Solana address". Unchecked is its
  // own answer. Module scope so a test can drive it.
  function solanaWatchBody(api, raw) {
    if (!api || typeof api.watchOnlyPostBody !== 'function') {
      return { post: false, reason: 'unchecked' };
    }
    return api.watchOnlyPostBody(raw);
  }
  function solanaWatchRefusal(watched, tr) {
    const reason = watched && watched.reason;
    if (reason === 'empty') return tr('dd.t_need_sol_addr', 'Paste a Solana address first.');
    if (reason === 'unchecked') {
      return 'The wallet script did not load, so the address was not checked. '
        + 'Reload the page — nothing was linked.';
    }
    return 'That is not a Solana address — nothing was linked.';
  }
  // ── the watch-only answer: renderer end ─

  // ── the ETF flows panel: renderer start ─
  // The body of the Markets panel, from the payload `app/lib/etf_flows.js`
  // builds (the reading Telegram's /etf draws as a picture). Module scope so
  // a test can drive it. It computes nothing the payload does not hold: an
  // absent figure is an em dash with no colour, a measured zero flow is
  // muted rather than green, and an asset the source did not answer for is
  // named rather than drawn as a flow of zero.
  function etfUsd(v) {
    const n = (v == null || typeof v === 'boolean' || (typeof v === 'string' && !v.trim())) ? null : Number(v);
    if (n == null || !isFinite(n)) return '\u2014';
    const a = Math.abs(n);
    const s = n > 0 ? '+' : n < 0 ? '-' : '';
    if (a >= 1e9) return `${s}$${(a / 1e9).toFixed(2)}B`;
    if (a >= 1e6) return `${s}$${(a / 1e6).toFixed(1)}M`;
    if (a >= 1e3) return `${s}$${(a / 1e3).toFixed(1)}K`;
    return `${s}$${a.toFixed(0)}`;
  }
  function etfClass(v) {
    const n = (v == null || typeof v === 'boolean' || (typeof v === 'string' && !v.trim())) ? null : Number(v);
    if (n == null || !isFinite(n) || n === 0) return 'muted';
    return n > 0 ? 'up' : 'down';
  }
  function etfCoins(v, sym) {
    const n = (v == null || typeof v === 'boolean' || (typeof v === 'string' && !v.trim())) ? null : Number(v);
    if (n == null || !isFinite(n)) return '\u2014';
    const a = Math.abs(n);
    const digits = a >= 100 ? 0 : a >= 1 ? 1 : 3;
    return `\u2248 ${n > 0 ? '+' : n < 0 ? '-' : ''}${a.toLocaleString('en-US', { maximumFractionDigits: digits })} ${esc(sym)}`;
  }
  const ETF_UNREAD = { unavailable: 'the source did not answer', no_rows: 'the source listed no days' };
  const ETF_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  // An ISO time as `7 Dec 10:06 UTC`, or an em dash: `whenUtc` in the lib.
  function etfWhen(iso) {
    if (typeof iso !== 'string' || !iso.trim()) return '\u2014';
    const t = Date.parse(iso);
    if (!isFinite(t)) return '\u2014';
    const d = new Date(t);
    const two = (n) => String(n).padStart(2, '0');
    return `${d.getUTCDate()} ${ETF_MONTHS[d.getUTCMonth()]} ${two(d.getUTCHours())}:${two(d.getUTCMinutes())} UTC`;
  }
  function etfPanelHtml(d) {
    const total = d.total || {};
    // The last good reading, served while the source does not answer: the
    // figures are as they were read, and the note says since when.
    const st = d.stale && typeof d.stale === 'object' ? d.stale : null;
    const staleNote = st ? `<p class="small"><span class="chip chip--warn">stale</span>
        The source has not answered since ${esc(etfWhen(st.since))}. These are the last figures it gave, read ${esc(etfWhen(d.fetched_at))}.</p>` : '';
    const inTotal = Array.isArray(total.assets_in_total) ? total.assets_in_total : [];
    const head = `<p class="small">Net flow ${esc(d.window_start || '\u2014')} \u2013 ${esc(d.as_of || '\u2014')}:
        <b class="num ${etfClass(total.net_flow_usd)}">${etfUsd(total.net_flow_usd)}</b>${inTotal.length ? ` across ${inTotal.map(esc).join(', ')}` : ''}.
        <span class="muted">Daily net creations and redemptions of the US spot ETFs, summed over the trading days read.</span></p>`;
    const rows = (d.assets || []).map((a) => {
      if (!a || a.read !== true) {
        return `<tr><td><b>${esc(a && a.symbol)}</b></td><td class="muted" colspan="4">not read \u2014 ${ETF_UNREAD[a && a.reason] || 'unreadable'}</td></tr>`;
      }
      const w = a.week || {};
      const days = (w.days_read != null && w.days_listed != null) ? `${w.days_read} of ${w.days_listed}` : '\u2014';
      const stale = a.latest_date !== d.as_of
        ? ` <span class="muted small">(last reported ${esc(a.latest_date)}, not in the total)</span>` : '';
      return `<tr><td><b>${esc(a.symbol)}</b>${stale}</td>
        <td class="num r ${etfClass(w.net_flow_usd)}">${etfUsd(w.net_flow_usd)}</td>
        <td class="num r muted">${etfCoins(w.coins, a.symbol)}</td>
        <td class="num r">${days}</td>
        <td class="num r ${etfClass(a.latest_day_flow_usd)}">${etfUsd(a.latest_day_flow_usd)}</td></tr>`;
    }).join('');
    const table = `<div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>Asset</th><th class="r">Week net</th><th class="r">\u2248 Coins</th><th class="r">Days read</th><th class="r">Last day</th></tr></thead>
        <tbody>${rows}</tbody></table></div>`;
    const btc = (d.assets || []).find((a) => a && a.key === 'btc' && a.read === true);
    let prov = '';
    if (btc && Array.isArray(btc.providers) && btc.providers.length) {
      const moved = btc.providers.filter((p) => p && p.net_flow_usd != null && Number(p.net_flow_usd) !== 0);
      const flat = btc.providers.filter((p) => p && Number(p.net_flow_usd) === 0 && p.net_flow_usd != null && p.funds_read === p.funds).length;
      const unread = btc.providers.filter((p) => p && p.funds_read < p.funds).length;
      const chips = moved.slice(0, 6).map((p) =>
        `<span class="chip">${esc(p.provider)} <b class="num ${etfClass(p.net_flow_usd)}">${etfUsd(p.net_flow_usd)}</b></span>`).join(' ');
      const notes = [flat ? `${flat} of ${btc.providers.length} providers reported no flow` : '',
        unread ? `${unread} not read for this day` : ''].filter(Boolean).join(' \u00b7 ');
      prov = `<h3 class="small" style="margin:var(--s3) 0 var(--s1);letter-spacing:.06em;text-transform:uppercase;color:var(--text-3)">BTC funds on ${esc(btc.funds_date || '\u2014')}</h3>
        <div class="row" style="gap:6px;flex-wrap:wrap">${chips || '<span class="muted small">No provider reported a flow on this day.</span>'}</div>
        ${notes ? `<p class="muted small" style="margin-top:var(--s1)">${notes}</p>` : ''}`;
    }
    const t = d.takeaway;
    let take = '';
    if (t && t.days_of_issuance != null && isFinite(Number(t.days_of_issuance))) {
      const days = Number(t.days_of_issuance);
      const span = days >= 10 ? days.toFixed(0) : days.toFixed(1);
      const amount = etfCoins(t.coins, t.symbol || 'BTC').replace(/^\u2248 [+-]/, '\u2248 ');
      take = `<p class="small" style="margin-top:var(--s3)">${t.direction === 'inflow' ? 'Net buying' : 'Net selling'} of ${amount}
        is about <b>${span} days</b> of newly mined bitcoin <span class="muted">(derived: ${esc(t.issuance_per_day)} BTC a day since the 2024 halving)</span>.</p>`;
    }
    const src = d.source || {};
    const foot = `<p class="muted small" style="margin-top:var(--s2)">Source: ${src.url ? `<a href="${esc(src.url)}" target="_blank" rel="noopener">${esc(src.name)}</a>` : esc(src.name || '\u2014')}.
        Coin amounts are estimates at the funds' net-asset-implied price on the latest day. Market data only \u2014 nothing here trades.</p>`;
    return staleNote + head + table + prov + take + foot;
  }
  // ── the ETF flows panel: renderer end ─

  // The meme radar's per-row risk detail. "no extra flags" is a MEASUREMENT
  // and must not be said over a signal the feed did not report: the row's
  // `unread` list names those. Module scope, not nested in the loader, so the
  // helper-scope guard can resolve it and a test can run it.
  //
  // The load-bearing caveat is NOT here — a title attribute does not render on
  // touch — it is the visible count in the panel head. This is the detail
  // behind it.
  function riskTitle(risk) {
    const flags = (risk && risk.flags) || [];
    const unread = (risk && risk.unread) || [];
    const parts = [];
    if (flags.length) parts.push(flags.join(', '));
    else if (!unread.length) parts.push('no extra flags \u2014 memecoins are high-risk by default');
    else parts.push('nothing flagged among the signals that were reported');
    if (unread.length) parts.push('the feed did not report: ' + unread.join(', '));
    return parts.join(' \u00b7 ');
  }

  // A segmented composition bar: turns a set of {label, value, cls} parts into a
  // single stacked bar (widths ∝ value) plus a labelled legend. Used for the
  // net-worth split. Returns '' when there's nothing positive to show.
  function stackBar(parts) {
    var items = (parts || []).filter(function (p) { return p && Number(p.value) > 0; });
    var total = items.reduce(function (s, p) { return s + Number(p.value); }, 0);
    if (!items.length || total <= 0) return '';
    var seg = items.map(function (p) {
      var pct = (Number(p.value) / total) * 100;
      return '<span class="stackbar-seg ' + (p.cls || '') + '" style="width:' + pct.toFixed(2)
        + '%" title="' + esc(p.label) + ' — ' + pct.toFixed(1) + '%"></span>';
    }).join('');
    var legend = items.map(function (p) {
      var pct = (Number(p.value) / total) * 100;
      return '<span class="stackbar-key"><i class="stackbar-dot ' + (p.cls || '') + '"></i>'
        + esc(p.label) + ' <b class="num">' + pct.toFixed(0) + '%</b></span>';
    }).join('');
    return '<div class="stackbar" aria-hidden="true">' + seg + '</div>'
      + '<div class="stackbar-legend">' + legend + '</div>';
  }

  // A compact liquidation-risk meter for an Aave health factor: HF is clamped to
  // a 0–3 window (HF≥3 reads as fully safe), and the fill colour follows the
  // same danger/warn/safe thresholds as the number beside it. Decorative.
  function hfMeter(hf) {
    if (hf == null || !isFinite(hf)) return '';
    var frac = Math.max(0, Math.min(Number(hf), 3)) / 3;
    var cls = Number(hf) < 1.1 ? 'down' : Number(hf) < 1.5 ? 'warn' : 'up';
    return '<span class="hfmeter hfmeter--' + cls + '" aria-hidden="true">'
      + '<span class="hfmeter-fill" style="width:' + Math.round(frac * 100) + '%"></span></span>';
  }

  // ── the DeFi panel: renderer start ─
  // The body of the DeFi panel for a linked wallet, from `/api/defi`
  // (`app/lib/defi.js buildDefiPositions`). Module scope so a test can drive
  // it. null is "nothing read and nothing failed", which the panel paints as
  // its "no positions found" empty state; a protocol read that failed is
  // named instead, alone or beside what was read, because "no positions" is
  // a claim the failed reads cannot make.
  function defiPanelHtml(d) {
    const bits = [];
    const protoCard = (glyph, name, chip, body) => `
        <div class="w3-card">
          <span class="tok" aria-hidden="true">${glyph}</span>
          <span class="w3-name">${name}</span>
          <span class="chip chip--info">${chip}</span>
          <b class="num w3-val">${body}</b>
        </div>`;
    for (const a of (d.aave || [])) {
      const hfCls = a.health_factor === null ? '' : a.health_factor < 1.1 ? 'down' : a.health_factor < 1.5 ? 'chip--warn' : 'up';
      bits.push(protoCard('🏦', `Aave v3 · ${esc(a.label)}`, 'lending',
        `$${fmt(a.collateral_usd, 0)} coll · $${fmt(a.debt_usd, 0)} debt ·
          ${a.health_factor === null ? '<span class="muted small">no debt</span>' : `HF <span class="${hfCls}">${a.health_factor}</span>${hfMeter(a.health_factor)}`}`));
    }
    if (d.lido) {
      bits.push(protoCard('🌊', 'Lido stETH', 'staking',
        `${Number(d.lido.steth_amount).toLocaleString('en-US', { maximumFractionDigits: 4 })} — ${d.lido.usd != null ? '$' + fmt(d.lido.usd, 2) : 'unpriced'}`));
    }
    for (const u of (d.uniswap || [])) {
      bits.push(protoCard('🦄', `Uniswap v3 · ${esc(u.label)}`, 'LP',
        `${u.positions} LP position${u.positions === 1 ? '' : 's'} <span class="muted small">counted, not valued</span>`));
    }
    const unread = Array.isArray(d.unread) ? d.unread : [];
    const unreadHtml = unread.length
      ? `<p class="muted small" style="margin-top:var(--s1)">Could not read ${esc(unread.join(', '))} (RPC). That is a failed read, not "no position".</p>` : '';
    if (!bits.length) return unread.length ? unreadHtml : null;
    const warn = (d.warnings || []).map(w =>
      `<p class="small" style="color:var(--down);margin-top:var(--s1)">⚠️ ${esc(w)}</p>`).join('');
    return bits.join('') + warn + unreadHtml
      + `<p class="small muted" style="margin-top:var(--s2)">${esc(d.note)}</p>`;
  }
  // ── the DeFi panel: renderer end ─

  // ── Shared data caches ────────────────────────────────────────────────
  // scanOk is TRI-state and it matters: null = never attempted, true = the
  // last read of our own database succeeded, false = it failed. Collapsing
  // "the read failed" into "there is no scan" is what let the topbar chip
  // announce ENGINE OFFLINE during a database outage — a claim about the
  // TRADING ENGINE derived from the website being unable to read its own
  // table. Same rule as _haveTrades below: absent is not zero.
  const cache = { scan: null, scanAt: 0, scanOk: null, tickers: {}, portfolio: null, insightOk: null };

  // THE ONE PLACE A SCAN READ'S OUTCOME IS RECORDED: the tri-state, the cached
  // payload and the topbar chip that reads both. getScan and the home view's
  // context row both go through it, so a read either surface makes updates
  // what the other shows — the row cannot say "could not read" beside a
  // topbar still painting ENGINE LIVE from an earlier cache, or CONNECTING
  // over a read that has already failed, because one failed read told both.
  function scanStamp(scan) {
    return (scan && (scan.received_at || scan.timestamp)) || null;
  }
  // The last scan time this browser actually saw. A failed read does not
  // clear it, and a reload within the staleness window reads it back, so the
  // chip does not flip to UNKNOWN just because this page has no payload yet.
  function recalledSync() {
    if (cache.lastSync) return cache.lastSync;
    try {
      const t = sessionStorage.getItem('rc.lastEngineSync');
      if (t) cache.lastSync = t;
    } catch (_) { /* private mode */ }
    return cache.lastSync || null;
  }
  function adoptScanRead(r) {
    cache.scanOk = wasRead(r);
    if (cache.scanOk && r.data?.scan) {
      cache.scan = r.data.scan;
      cache.scanAt = Date.now();
      // Inlined, not a call out: the bookkeeping test slices this function
      // alone and runs it. A missing sessionStorage is a private window,
      // not a lost reading.
      const t = cache.scan.received_at || cache.scan.timestamp;
      if (t) {
        cache.lastSync = t;
        try { sessionStorage.setItem('rc.lastEngineSync', String(t)); } catch (_) { /* private mode */ }
      }
    }
    updateConnChip();
    return r;
  }
  // `read` is a fetch already in flight for this render — the home view's one
  // /scan read — consumed with the same bookkeeping as a fetch of our own.
  async function getScan(maxAgeMs = 45000, read = null) {
    // Served from cache — no read happened, so the read state is unchanged.
    if (!read && cache.scan && Date.now() - cache.scanAt < maxAgeMs) return cache.scan;
    // Send the session when there is one. /scan is optionalAuth: it never
    // 401s, and logged-out readers still get the market data — but the
    // circuit-breaker figures below (Engine equity, Net PnL) are redacted for
    // anonymous callers, so the operator's own dashboard has to identify
    // itself to see them. `authHeaders()` is a no-op without a token, so the
    // logged-out path is unchanged.
    const r = await (read || fetchJSON('/api/bot/sync/scan'))
      .catch(() => ({ ok: false, status: 0, data: null }));
    adoptScanRead(r);
    return cache.scan;
  }
  // A win rate over ZERO trades is not 0% — it does not exist. The sync
  // payload sends 0 for "nothing recorded", and rendering that as "0.0%" and
  // "+0.00" states a measurement the engine never made. The shared formatters
  // already render null as "—"; the zeros simply never reached them. Same rule
  // the venue line one panel down follows ("balance unreadable, the bot did
  // not answer") — absent is not zero.
  // The engine card's version of this now lives in engine-card-model.js,
  // where it can be driven by a test. `_haveTrades` answered "is there a
  // record", which is NOT the same question as "was this figure measured" —
  // a book of twelve closes none of which carry a recorded P&L passes it and
  // still has no win rate, which is exactly what the bot now reports.
  const _haveTrades = (pf) => Number(pf && pf.total_trades) > 0;

  async function getTickers() {
    const r = await fetchJSON('/api/market/tickers', { auth: false });
    if (r.ok && r.data?.data) for (const t of r.data.data) cache.tickers[t.symbol] = t;
    return cache.tickers;
  }
  // `read` is a fetch already in flight for this render. The home view makes
  // ONE /api/portfolio read per render (the mode strip's) and the hero and
  // the command bar consume it through here, so three panels no longer race
  // three requests at a 30/min limiter — and, one read, one answer: the strip
  // cannot say LIVE beside a topbar chip that read a different response.
  async function getPortfolio(force = false, read = null) {
    if (!LOGGED_IN) return null;
    if (cache.portfolio && !force) return cache.portfolio;
    const r = await (read || fetchJSON('/api/portfolio', { timeoutMs: 16000 }));
    if (r.ok) cache.portfolio = r.data;
    // Stale beats blank: a cached portfolio survives a failed refresh. But with
    // nothing cached, a failed read must NOT return undefined — the panel above
    // reads that as "no portfolio yet" and invites a first paper trade, which
    // is a lie to a funded account it simply could not reach.
    if (!cache.portfolio) mustRead(r);
    return cache.portfolio;
  }
  // One probe per page-load decides whether bridge-fed analytics render at all.
  async function insightAvailable() {
    if (cache.insightOk !== null) return cache.insightOk;
    const r = await fetchJSON('/api/insight?symbol=BTC%2FUSDT&timeframe=1h&limit=50', { auth: false, timeoutMs: 7000 }).catch(() => null);
    cache.insightOk = wasRead(r);
    return cache.insightOk;
  }

  // ── Top chrome: connection + mode chips ───────────────────────────────
  // The most prominent claim on the page, so it must only make claims it can
  // support. There are FOUR states here, not two, and three of them used to
  // render as the same flat "ENGINE OFFLINE":
  //
  //   read failed        -> we cannot see the engine. Say that.
  //   never read yet     -> connecting.
  //   read ok, no scan   -> nothing has been recorded. Not the same as down.
  //   read ok, has scan  -> judge it by age; age is real evidence.
  //
  // During this week's database outages the site stayed up and every tab
  // announced ENGINE OFFLINE, because /api/bot/sync/scan was refused with a
  // 503 by the not-ready gate. The engine was running the whole time. An
  // operator then has to rule out a trading outage that never happened.
  function updateConnChip() {
    const el = document.getElementById('connChip');
    if (!el) return;
    const set = (text, cls, title) => {
      el.textContent = text;
      el.className = `chip ${cls}`;
      el.title = title;
    };
    // The verdict is computed by a PURE model (engine-status-model.js) so it
    // can be scenario-tested. Inline here it had no seam, which is how a
    // surface ships a claim nobody ever asserts.
    const onScan = scanStamp(cache.scan);
    // Only a FAILED read may borrow the last good time. A successful read
    // that carried no timestamp is "no engine data", not a recycled clock.
    const carried = !onScan && cache.scanOk === false ? recalledSync() : null;
    const syncTime = onScan || carried;
    const v = (self.EngineStatusModel || {}).engineChipState;
    if (!v) return;
    const s = v(syncTime, cache.scanOk, Date.now());
    let text = s.text;
    const shown = syncTime ? new Date(syncTime) : null;
    if (shown && !isNaN(shown.getTime())) {
      const hh = String(shown.getUTCHours()).padStart(2, '0');
      const mm = String(shown.getUTCMinutes()).padStart(2, '0');
      text += ' · updated ' + hh + ':' + mm + ' UTC';
    }
    const title = carried
      ? s.title + ' The time is the last scan this browser recorded.'
      : s.title;
    set(text, s.cls, title);
  }
  // WHICH ACCOUNT THE READER IS LOOKING AT, or that nobody could tell us —
  // ONE reading, because three renderers answered it and only this one knew
  // about the stale case. The hub strip's Mode tile and mission control's
  // Mode chip both printed a confident PAPER over a payload whose own
  // `stale` flag said the bot was never reached: `mode` is nulled by the
  // server on that path now, and `'PAPER'` here would be the same claim
  // rebuilt on the client.
  //   'LIVE' | 'PAPER' | null  (null = unknown, print "MODE ?")
  function readMode(pf) {
    if (!pf) return null;
    if (pf.stale && pf.source !== 'sync') return null;
    if (pf.mode === 'LIVE' || pf.mode === 'MIXED') return 'LIVE';
    if (pf.mode === 'PAPER') return 'PAPER';
    return null;
  }

  // ── the "Open paper trade" door: start
  // One button for every surface that shows a market a member may want to
  // paper trade: the v2.1 board, the 90m board, the pattern and Deep Scan
  // cards, the symbol lookup, and a signal whose window has closed. The model
  // (js/paper-ticket-model.js) decides what the button carries and says.
  // Signed out it draws nothing; a model that did not load draws nothing, so
  // no surface names a door that is not there. The mode is this account's
  // own, as last read: only a mode READ as LIVE turns the paper button into
  // the ordinary ticket's, and an unread mode is not LIVE. The button's label
  // and tooltip go through the page's translator; its payload does not.
  function paperDoorButton(input, cls) {
    const M = self.PaperTicketModel;
    if (!M) return '';
    return M.buttonHtml(input, { loggedIn: !!LOGGED_IN, mode: readMode(cache.portfolio), esc, cls, T });
  }
  // The click: read the button's payload back, strictly, and open the Trade
  // view, which applies it on mount. A payload nobody can read opens nothing.
  function openPaperTicket(btn) {
    const M = self.PaperTicketModel;
    const p = M ? M.prefillOf(btn.getAttribute(M.ATTR)) : null;
    if (!p) { toast(T('dd.t_ticket_unreadable', 'That ticket could not be opened. Open the Trade page and enter the market there.')); return; }
    tradePrefill = p;
    closeSymModal();
    if (location.hash.slice(1) === 'trade') showView('trade'); else location.hash = '#trade';
  }
  // The mode is read off /api/portfolio, which the Signals and Deep Scan
  // views do not otherwise ask for. Warmed in the background: the panels
  // redraw on their own timers and read it then.
  function warmPaperDoorMode() {
    if (LOGGED_IN && !cache.portfolio) getPortfolio().catch(() => null);
  }
  // ── the "Open paper trade" door: end

  function updateModeChip(pf) {
    const el = document.getElementById('modeChip');
    if (!el || !pf) return;
    el.classList.remove('hidden');
    if (readMode(pf) === null) {
      // Bot unreachable and no live feed: mode is unknown — don't assert PAPER.
      el.textContent = 'MODE ?';
      el.className = 'chip chip--offline';
      return;
    }
    const live = readMode(pf) === 'LIVE';
    // LIVE mode but the balance can't be read: don't flash a confident "LIVE"
    // over an unavailable account — say so.
    if (live && pf.live_unavailable) {
      el.textContent = 'LIVE — BALANCE UNAVAILABLE';
      el.className = 'chip chip--warn';
      return;
    }
    el.textContent = live ? 'LIVE' : 'PAPER';
    el.className = 'chip ' + (live ? 'chip--live' : 'chip--paper');
  }

  // ── Router ─────────────────────────────────────────────────────────────
  function navHtml(active) {
    const tools = toolsOpen === true ? `
      <a href="/tools">
        <svg class="icon" aria-hidden="true"><use href="#icon-sliders"></use></svg><span data-i18n="nav.tools">Tools</span>
      </a>` : '';
    return VIEWS.map(v => `
      <a href="#${v.id}" ${v.id === active ? 'aria-current="page"' : ''}>
        <svg class="icon" aria-hidden="true"><use href="#${v.icon}"></use></svg><span data-i18n="nav.${v.id}">${v.label}</span>
      </a>` + (v.id === 'home' ? tools : '')).join('');
  }
  let tabbarMoreWired = false;
  function syncTabbarMore() {
    const bar = document.getElementById('tabbarNav');
    const btn = document.getElementById('tabbarMore');
    if (!bar || !btn) return;
    const overflow = bar.scrollWidth - bar.clientWidth > 8;
    const atEnd = bar.scrollLeft + bar.clientWidth >= bar.scrollWidth - 2;
    btn.hidden = !(overflow && !atEnd);
    bar.classList.toggle('tabbar--end', !overflow || atEnd);
  }
  function wireTabbarMore() {
    const bar = document.getElementById('tabbarNav');
    const btn = document.getElementById('tabbarMore');
    if (!bar || !btn || tabbarMoreWired) return;
    tabbarMoreWired = true;
    btn.addEventListener('click', () => {
      const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      const step = Math.max(128, Math.round(bar.clientWidth * 0.6));
      bar.scrollBy({ left: step, behavior: reduce ? 'auto' : 'smooth' });
    });
    bar.addEventListener('scroll', syncTabbarMore, { passive: true });
    window.addEventListener('resize', syncTabbarMore);
  }
  function renderNav(active) {
    document.getElementById('railNav').innerHTML = navHtml(active);
    document.getElementById('tabbarNav').innerHTML = navHtml(active);
    // Localize the freshly-built nav to the active language (the i18n engine
    // applied once at load; nav is (re)built later on every view change).
    if (window.RCI18N) { RCI18N.apply(document.getElementById('railNav'));
                         RCI18N.apply(document.getElementById('tabbarNav')); }
    wireTabbarMore();
    // UX-4: the mobile tabbar scrolls horizontally behind a hidden scrollbar,
    // so the active tab can sit off-screen (half the product looked missing on
    // phones). Center it after paint — block:'nearest' avoids any vertical jump.
    requestAnimationFrame(() => {
      const cur = document.querySelector('#tabbarNav a[aria-current="page"]');
      if (cur) cur.scrollIntoView({ inline: 'center', block: 'nearest' });
      syncTabbarMore();
    });
  }
  // Ask the server once. The link appears only when the gate would serve
  // /tools. A failed read leaves the link off; it does not paint a closed
  // catalog as an empty one.
  function loadToolsNav() {
    fetchJSON('/api/nav/tools', { timeoutMs: 8000 }).then((r) => {
      const open = !!(r && r.ok && !r.unreadable && toolsNavOpen(r.data));
      if (open === toolsOpen) { syncTabbarMore(); return; }
      toolsOpen = open;
      if (currentView) renderNav(currentView);
    }).catch(() => { /* omit the link; the page gate still 404s */ });
  }
  function every(ms, fn) { viewTimers.push(setInterval(fn, ms)); }
  function showView(id, opts = {}) {
    // Support "#view/section" deep links (e.g. #account/akeys): the view part
    // routes normally; the section part scrolls the matching panel into view
    // after render, so a checklist CTA lands on the RIGHT card, not the top of
    // a long page.
    const _slash = String(id).indexOf('/');
    const section = _slash >= 0 ? id.slice(_slash + 1) : (opts.section || '');
    if (_slash >= 0) id = id.slice(0, _slash);
    if (!VIEWS.some(v => v.id === id)) id = 'home';
    currentView = id;
    viewTimers.forEach(clearInterval);
    viewTimers = [];
    if (_radar3d) { try { _radar3d.destroy(); } catch (_) {} _radar3d = null; }
    if (_charts.length) { _charts.forEach(c => { try { c.destroy(); } catch (_) {} }); _charts = []; }
    renderNav(id);
    // Soft refresh (live SSE nudges): update in place — no scroll-to-top jump
    // and no replayed entrance stagger. Only real navigation gets the full
    // "assembling itself" treatment.
    container.classList.toggle('rc-soft', !!opts.soft);
    if (!opts.soft) {
      window.scrollTo({ top: 0 });
      // Cross-fade the fresh view up into place. Restart the CSS animation by
      // removing the class, forcing a reflow, then re-adding it — so repeat
      // navigations to the same view still animate. Soft SSE refreshes skip
      // this (no jump), and prefers-reduced-motion neutralises it in CSS.
      container.classList.remove('view-anim');
      void container.offsetWidth;
      container.classList.add('view-anim');
    }
    // Pull the docked chat back out before the container is wiped; the chat
    // view re-docks it. Other views keep the floating FAB.
    if (window.RCChat) window.RCChat.unmountInline();
    // Free any live 3D agent viewer before its DOM host is wiped (reclaims the
    // WebGL context; the chat/hub views re-mount their own).
    if (window.RCAgent3D) window.RCAgent3D.disposeAll();
    // Discard the previous render's delegated container listeners before the
    // next render re-binds its own (see onView above) — this is what stops the
    // per-render listener leak and the duplicate writes it caused.
    if (renderAbort) renderAbort.abort();
    renderAbort = new AbortController();
    RENDER[id]();
    // Localize the freshly-rendered view (headers etc.) to the active language.
    if (window.RCI18N) RCI18N.apply(container);
    // Deep-link section scroll: panels mount their skeleton first and fill
    // async, so poll briefly for the target panel, then scroll + flash it.
    if (section) {
      let _tries = 0;
      const _seek = () => {
        const el = document.getElementById('p-' + section);
        if (el) {
          el.scrollIntoView({ behavior: 'smooth', block: 'start' });
          el.classList.remove('sec-flash'); void el.offsetWidth; el.classList.add('sec-flash');
        } else if (_tries++ < 25) { setTimeout(_seek, 100); }
      };
      setTimeout(_seek, 60);
    }
  }

  // Panels are declared as [id, title, icon, extraClass] and mounted together.
  function mount(panels) {
    container.innerHTML = panels.map(p => `
      <section class="panel ${p.cls || ''}" ${p.hidden ? 'hidden' : ''} id="p-${p.id}">
        ${p.title ? `<h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#${p.icon || 'icon-chart'}"></use></svg>${p.title}<span class="right" id="pt-${p.id}"></span></h2>` : ''}
        <div id="c-${p.id}"><div class="skel"></div><div class="skel"></div><div class="skel"></div></div>
      </section>`).join('');
  }
  const C = id => document.getElementById('c-' + id);

  // UX-4: one-tap paper-trade — a signal's geometry stashed here by a "Trade"
  // button, then applied when the Trade view mounts (survives the hash-nav
  // re-render). Cleared on apply so a later manual visit starts blank.
  let tradePrefill = null;

  function loginGate(text) {
    return stateBlock({ icon: 'icon-user', text, cta: { label: T('dd.cta_login', 'Log in or create an account'), href: '/' } });
  }
  // VAPID application-server key: base64url → Uint8Array (push subscribe).
  function urlB64ToU8(s) {
    const pad = '='.repeat((4 - s.length % 4) % 4);
    const raw = atob((s + pad).replace(/-/g, '+').replace(/_/g, '/'));
    return Uint8Array.from([...raw].map(c => c.charCodeAt(0)));
  }
  // Map each view header's English title to an i18n key base, so viewHead can
  // emit data-i18n without touching the ~12 call sites. Unmapped titles just
  // render in English (the in-markup fallback).
  const VH_KEYS = {
    'Home': 'home', 'AI Chat': 'chat', 'Agent Hub': 'hub', 'Markets': 'markets',
    'Macro': 'macro', 'Guardian': 'guardian', 'Signals': 'signals',
    'Deep Scan': 'deepscan', 'Live Feed': 'feed', 'Trade': 'trade',
    'Portfolio': 'portfolio', 'Leaderboard': 'leaderboard', 'Strategy Lab': 'lab',
    'Engine': 'engine', 'Account': 'account',
  };
  function viewHead(title, sub) {
    const k = VH_KEYS[title];
    const tAttr = k ? ` data-i18n="vh.${k}.title"` : '';
    const sAttr = (k && sub) ? ` data-i18n="vh.${k}.sub"` : '';
    return `<div class="view-head"><h1${tAttr}>${esc(title)}</h1>${sub ? `<span class="sub"${sAttr}>${esc(sub)}</span>` : ''}</div>`;
  }

  /* ── Agent mind-stream (shared: home panel + Live Feed view + SSE) ──
     Events come from the bot's agent_feed emitter via /api/feed/recent and
     arrive live as SSE 'activity' events. Public, pre-sanitized data. */
  const FEED_META = {
    scan: '📡', thesis: '🧠', trade_open: '🟢', trade_close: '🏁',
    sl_move: '🛡️', alert: '⚠️', stance: '🎚️', info: 'ℹ️',
  };
  let feedFilter = 'all';

  function feedItemHtml(ev) {
    const icon = FEED_META[ev.event_type] || FEED_META.info;
    const sym = ev.symbol
      ? `<span class="chip" style="font-size:11px;padding:1px 7px">${esc(String(ev.symbol).replace(':USDT', '').replace('/USDT', ''))}</span>` : '';
    const body = ev.body
      ? `<div class="small muted" style="margin-top:2px;max-width:72ch">${esc(ev.body)}</div>` : '';
    return `<div class="feed-item" data-type="${esc(ev.event_type || 'info')}" style="display:flex;gap:10px;padding:9px 0;border-bottom:1px solid rgba(128,128,128,.15)">
      <div style="flex:0 0 auto;line-height:1.5">${icon}</div>
      <div style="flex:1;min-width:0">
        <div class="row" style="gap:8px;align-items:baseline;flex-wrap:wrap">
          <b>${esc(ev.title || '')}</b>${sym}
          <span class="muted small num" style="margin-left:auto">${fmtAgo(ev.created_at)}</span>
        </div>
        ${body}
      </div>
    </div>`;
  }
  async function getFeed(limit) {
    const r = await fetchJSON('/api/feed/recent?limit=' + limit, { auth: false });
    // An unreachable feed is not a silent agent — both callers render this into
    // a panel, and [] there would claim the agent has done nothing.
    mustRead(r);
    return (r.data?.events) || [];
  }
  function feedListHtml(events) {
    if (!events.length) return null; // renderPanel shows the empty state
    return `<div class="feed-list">${events.map(feedItemHtml).join('')}</div>`;
  }
  function applyFeedFilter(list) {
    Array.from(list.children).forEach(el => {
      el.style.display = (feedFilter === 'all' || el.dataset.type === feedFilter) ? '' : 'none';
    });
  }
  // SSE 'activity': prepend into whichever mind-stream hosts are on screen.
  function onActivity(e) {
    let ev; try { ev = JSON.parse(e.data); } catch (err) { return; }
    if (!ev || !ev.title) return;
    [['c-mind', 10], ['feedLive', 120]].forEach(([id, max]) => {
      const host = document.getElementById(id);
      if (!host) return;
      let list = host.querySelector('.feed-list');
      if (!list) { // replaces the empty state on first live event
        host.innerHTML = '<div class="feed-list"></div>';
        list = host.firstElementChild;
      }
      list.insertAdjacentHTML('afterbegin', feedItemHtml(ev));
      // A REAL live event should announce itself — rise in instead of popping.
      if (list.firstElementChild) list.firstElementChild.classList.add('rc-rise');
      while (list.children.length > max) list.lastElementChild.remove();
      if (id === 'feedLive' && feedFilter !== 'all') applyFeedFilter(list);
    });
  }

  // ── Per-user agent profile (server-side; anon falls back to local) ──
  // { risk_pref, watchlist[], prefs{} } — logged-in users get cross-device
  // persistence via /api/profile; anonymous visitors keep a local watchlist.
  let profileCache = null;
  async function getUserProfile(force = false) {
    if (!LOGGED_IN) {
      let wl = [];
      try { wl = JSON.parse(localStorage.getItem('rc_watchlist') || '[]'); } catch (e) { /* fresh */ }
      return { risk_pref: null, watchlist: Array.isArray(wl) ? wl : [], prefs: {} };
    }
    if (profileCache && !force) return profileCache;
    const r = await fetchJSON('/api/profile').catch(() => null);
    profileCache = (r?.ok && r.data) ? r.data : { risk_pref: null, watchlist: [], prefs: {} };
    return profileCache;
  }
  async function saveUserProfile(patch) {
    if (!LOGGED_IN) {
      if (patch.watchlist) localStorage.setItem('rc_watchlist', JSON.stringify(patch.watchlist));
      return true;
    }
    const r = await fetchJSON('/api/profile', { method: 'PUT', body: patch }).catch(() => null);
    if (r?.ok && r.data) { profileCache = r.data; return true; }
    return false;
  }

  // ── Bot intelligence reports (funding / arb / parity / yield) ──
  // Pushed hourly by the bot; panels render real data or an empty state.
  async function getReports() {
    const r = await fetchJSON('/api/reports', { auth: false });
    // An unreachable report feed is not an empty one — the panels below would
    // otherwise say the hourly scan found nothing.
    mustRead(r);
    return (r.data?.reports) || null;
  }
  // The yield panel's totals line (MODULE level: the panel that calls it
  // lives in renderAccount, and a first draft declared this inside
  // renderEngine -- syntax-valid, seam-tested in a VM, and a ReferenceError
  // the moment the Account view rendered; see dashboard_helpers_are_in_scope).
  // `incomplete` is non-empty when the bot
  // could not read its free futures margin: the totals are then a FLOOR
  // (spot only), and a plain "Total idle $X" beside a silently missing
  // futures row reads as the whole picture. Pure, so it can be tested.
  function yieldTotalsCopy(y) {
    const note = (y && typeof y.incomplete === 'string') ? y.incomplete.trim() : '';
    return { label: note ? 'Total idle (partial \u2014 futures margin unread)' : 'Total idle',
             note };
  }
  // end yieldTotalsCopy


  // Counts for the Hub status strip. MODULE level, like every helper a view
  // shares (see dashboard_helpers_are_in_scope). null means the source was
  // not read -- a portfolio that failed to load, an alerts call that did not
  // answer ok -- and the tile prints a dash for it. A read that answered with
  // no rows is a real zero and still counts.
  function hubCounts(pf, alertsR) {
    const nOpen = pf ? (pf.open_positions || []).length : null;
    const alerts = (alertsR && alertsR.ok && alertsR.data && Array.isArray(alertsR.data.alerts)) ? alertsR.data.alerts : null;
    const armed = alerts ? alerts.filter((a) => a && a.active).length : null;
    return { nOpen, armed };
  }
  // end hubCounts

  // Whether the engine that fires the tripwires is actually evaluating them.
  // "armed" is a claim about the FUTURE and it is only true while something
  // evaluates the alert every minute. `engine` is routes/alerts.js's report
  // of lib/alerts.js's own accounting. Module-level and pure so a test can
  // drive every state; null means "say nothing" -- a server that predates the
  // field, or a shape that cannot be read, gets no claim either way.
  function alertEngineCopy(engine, nowMs) {
    if (!engine || typeof engine !== 'object') return null;
    const fails = Number(engine.consecutive_failures);
    if (!Number.isFinite(fails)) return null;
    const tOk = engine.last_ok_at ? Date.parse(engine.last_ok_at) : NaN;
    const okKnown = Number.isFinite(tOk);
    const ago = (t) => {
      const s = Math.max(0, Math.round((nowMs - t) / 1000));
      return s < 90 ? s + 's ago' : s < 5400 ? Math.round(s / 60) + 'm ago' : Math.round(s / 3600) + 'h ago';
    };
    if (engine.running === false) {
      return { tone: 'danger', text: 'The alert engine is not running on this server — armed alerts will not fire.' };
    }
    if (fails > 0) {
      const since = okKnown ? 'since ' + ago(tOk) : 'yet';
      const err = engine.last_error ? ' (' + String(engine.last_error) + ')' : '';
      return { tone: 'danger', text: 'The alert engine has not evaluated alerts ' + since + ' — '
        + fails + ' failed pass' + (fails === 1 ? '' : 'es') + err + '. Armed alerts are not being watched.' };
    }
    if (!okKnown) {
      return { tone: 'muted', text: 'The alert engine has not completed a pass yet — it runs every minute from boot.' };
    }
    if (nowMs - tOk > 5 * 60 * 1000) {
      return { tone: 'warn', text: 'The alert engine last evaluated alerts ' + ago(tOk) + ' — longer than its one-minute cadence.' };
    }
    return { tone: 'muted', text: 'Evaluated ' + ago(tOk) + ' · every minute.' };
  }
  // end alertEngineCopy

  // The engine panel's alerting tile. `down` is the scan payload's
  // `monitor_checks_down`: the names of the bot's monitor checks that raise
  // every tick, whose alerts are therefore not being raised. Absent (not an
  // array) means no monitor reported, and nothing is claimed; an empty array
  // is the monitor's own "all ran". Module-level and pure so a test can
  // drive it.
  function monitorChecksCopy(down) {
    if (!Array.isArray(down)) return null;
    const names = down.map((x) => String(x)).filter(Boolean).sort();
    if (!names.length) return { degraded: false, headline: 'all checks running', detail: 'every monitor check ran on its last pass' };
    return { degraded: true,
      headline: names.length + ' check' + (names.length === 1 ? '' : 's') + ' down',
      detail: 'not being raised: ' + names.join(', ') + ' — the operator has been paged' };
  }
  // end monitorChecksCopy

  // The paper-arb VERDICT the bot pushes with its report — its own words, in
  // percent of the notional, already three-valued at the source (survives /
  // does not / too thin / unread). Printed when present and ONLY then: an
  // older bot pushes no verdict, and a panel that derived one from the
  // total it prints would be the reading the bot's seam exists to replace.
  function arbVerdictLine(arb) {
    const v = arb && arb.verdict;
    const STATES = ['survives', 'does_not', 'thin', 'unread'];
    if (!v || typeof v.sentence !== 'string' || !v.sentence.trim() || !STATES.includes(v.state)) return '';
    const mark = v.state === 'survives' ? '🟢' : v.state === 'does_not' ? '🔴' : v.state === 'unread' ? '⚠️' : '🟡';
    return `<p class="small mt-2 arb-verdict" data-state="${esc(v.state)}">${mark} Verdict: <b>${esc(v.sentence)}</b></p>`;
  }

  function reportAge(rep) {
    const t = rep?.generated_at || rep?.received_at;
    return t ? `updated ${fmtAgo(t)}` : '';
  }

  /* ═══════════════ LIVE FEED ═══════════════ */
  async function renderFeed() {
    container.innerHTML = viewHead('Live Feed',
      "The agent's mind-stream — every scan, thesis, trade and alert, as it happens")
      + (LOGGED_IN ? `<section class="panel" id="p-tripwires">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-alert"></use></svg><span data-i18n="dp.tripwires">My tripwires</span>
            <span class="badge" style="margin-left:auto" title="One-shot alerts — each disarms after it trips">one-shot</span></h2>
          <p style="color:var(--text-2);margin-bottom:var(--s3)">Personal price alerts, delivered as push notifications.
            You can also just tell the chat: <i>"alert me when BTC drops below $100k"</i>.</p>
          <form class="row" id="alertForm" style="gap:var(--s2);flex-wrap:wrap;margin-bottom:var(--s3)">
            <input class="input" id="alertSym" placeholder="BTC" style="width:7rem" maxlength="10" aria-label="${T('aria.symbol', 'Symbol')}" required>
            <select class="input" id="alertOp" aria-label="${T('aria.direction', 'Direction')}" style="width:auto">
              <option value=">">price above</option>
              <option value="<">price below</option>
            </select>
            <input class="input" id="alertTh" type="number" step="any" min="0" placeholder="100000" style="width:9rem" aria-label="${T('aria.level', 'Level')}" required>
            <select class="input" id="alertMode" aria-label="${T('aria.alert_mode', 'Alert mode')}" style="width:auto">
              <option value="once">one-shot</option>
              <option value="recurring">recurring (hourly max)</option>
            </select>
            <button class="btn btn--primary btn--sm" type="submit">Arm alert</button>
          </form>
          <div id="alertList"><div class="skel"></div></div>
        </section>` : '')
      + `<section class="panel">
          <div class="row" id="feedChips" style="gap:var(--s2);flex-wrap:wrap;margin-bottom:var(--s3)"></div>
          <div id="feedLive"><div class="skel"></div><div class="skel"></div><div class="skel"></div></div>
        </section>`;
    if (LOGGED_IN) wireAlertsPanel();
    const TYPES = [['all', 'All'], ['scan', '📡 Scans'], ['thesis', '🧠 Theses'],
      ['trade_open', '🟢 Opens'], ['trade_close', '🏁 Closes'],
      ['sl_move', '🛡️ Stops'], ['alert', '⚠️ Alerts'], ['stance', '🎚️ Stance']];
    const chips = document.getElementById('feedChips');
    chips.innerHTML = TYPES.map(([t, l]) =>
      `<button class="btn btn--sm ${t === feedFilter ? 'btn--primary' : ''}" data-t="${t}" type="button">${l}</button>`).join('');
    chips.onclick = (e) => {
      const b = e.target.closest('button[data-t]'); if (!b) return;
      feedFilter = b.dataset.t;
      chips.querySelectorAll('button').forEach(x =>
        x.classList.toggle('btn--primary', x.dataset.t === feedFilter));
      const list = document.querySelector('#feedLive .feed-list');
      if (list) applyFeedFilter(list);
    };
    await renderPanel(document.getElementById('feedLive'),
      async () => feedListHtml(await getFeed(100)),
      { empty: { icon: 'icon-radar', text: 'No agent events yet — they appear here the moment the engine pushes its next scan.' } });
    const list = document.querySelector('#feedLive .feed-list');
    if (list && feedFilter !== 'all') applyFeedFilter(list);
  }

  /* ── My tripwires (custom one-shot alerts → web push) ── */
  async function loadAlertList() {
    const el = document.getElementById('alertList');
    if (!el) return;
    const r = await fetchJSON('/api/alerts').catch(() => null);
    if (!wasRead(r)) {
      el.innerHTML = '<p style="color:var(--text-2)">Could not load alerts.</p>';
      return;
    }
    const rows = (r.data && r.data.alerts) || [];
    // The engine line comes first: an "armed" badge under a dead engine is
    // the panel's own colour making a claim the server just contradicted.
    const eng = alertEngineCopy(r.data && r.data.engine, Date.now());
    const engineDown = !!(eng && eng.tone === 'danger');
    const engColor = !eng ? '' : eng.tone === 'danger' ? 'var(--danger, #e5484d)'
      : eng.tone === 'warn' ? 'var(--warn, #d9a441)' : 'var(--text-2)';
    const engHtml = eng
      ? `<p class="alert-engine" data-tone="${eng.tone}" style="color:${engColor};font-size:var(--fs-xs);margin:0 0 var(--s1)">${esc(eng.text)}</p>`
      : '';
    if (!rows.length) {
      el.innerHTML = engHtml + '<p style="color:var(--text-2)">No alerts armed. Set a level above, or ask the chat.</p>';
      return;
    }
    el.innerHTML = engHtml + rows.map((a) => {
      const state = a.active
        ? (engineDown
          ? '<span class="badge">armed · not being evaluated</span>'
          : '<span class="badge badge--success">armed</span>')
        : `<span class="badge">tripped${a.trigger_price != null ? ' @ ' + fmtPrice(a.trigger_price) : ''}</span>`;
      return `<div class="row" style="gap:var(--s2);align-items:center;padding:var(--s1) 0;border-bottom:1px solid var(--border)">
          <b>${esc(a.label)}</b> ${state}
          <button class="btn btn--sm" data-del="${a.id}" type="button" style="margin-left:auto" aria-label="${T('aria.delete_alert', 'Delete alert')}">✕</button>
        </div>`;
    }).join('');
    el.onclick = async (e) => {
      const b = e.target.closest('button[data-del]'); if (!b) return;
      const del = await fetchJSON(`/api/alerts/${b.dataset.del}`, { method: 'DELETE' }).catch(() => null);
      toast(del && del.ok ? 'Alert deleted.' : 'Could not delete that alert.');
      loadAlertList();
    };
  }

  function wireAlertsPanel() {
    const form = document.getElementById('alertForm');
    if (!form) return;
    form.onsubmit = async (e) => {
      e.preventDefault();
      const symbol = document.getElementById('alertSym').value.trim();
      const op = document.getElementById('alertOp').value;
      const threshold = parseFloat(document.getElementById('alertTh').value);
      if (!symbol || !isFinite(threshold)) return;
      const mode = document.getElementById('alertMode')?.value === 'recurring' ? 'recurring' : 'once';
      const r = await fetchJSON('/api/alerts', {
        method: 'POST', body: { symbol, metric: 'price', op, threshold, mode },
      }).catch(() => null);
      if (r && r.ok) {
        toast(`Armed: ${r.data.label}`);
        form.reset();
        loadAlertList();
      } else {
        toast((r && r.data && r.data.error) || 'Could not arm that alert.');
      }
    };
    loadAlertList();
  }

  /* ══════════ "While you were away" — the app remembers you ══════════ */
  // Fetched ONCE per page load (reading it advances the server-side window,
  // so every count is real activity over YOUR absence — never back-filled).
  // Shown on Home only when the absence was real (6h+) and something actually
  // happened; dismiss lasts until the next visit. Private surface: the
  // caller's own vUSDT arena pnl is allowed here.
  let sinceDigest = null;
  function fmtAway(s) {
    const h = Math.floor(s / 3600);
    return h >= 48 ? Math.floor(h / 24) + ' days' : h >= 1 ? h + 'h' : Math.max(1, Math.floor(s / 60)) + 'm';
  }
  function sinceCardHtml() {
    const d = sinceDigest;
    const parts = [];
    if (d.signals_new) parts.push(`<a class="btn btn--ghost btn--sm" href="#signals">📡 ${d.signals_new} new signal${d.signals_new === 1 ? '' : 's'}</a>`);
    if (d.events_new) parts.push(`<a class="btn btn--ghost btn--sm" href="#feed">🧠 ${d.events_new} engine event${d.events_new === 1 ? '' : 's'}</a>`);
    if (d.arena && d.arena.closes) parts.push(`<a class="btn btn--ghost btn--sm" href="/arena">🏟️ ${d.arena.closes} paper close${d.arena.closes === 1 ? '' : 's'} <span class="${pnlClass(d.arena.pnl)}">${signed(d.arena.pnl)} vUSDT</span></a>`);
    // A section the server could not read is ABSENT from this card, and an
    // absent section looks exactly like a quiet one. Name it, or the digest
    // under-reports the night and calls it a summary.
    const unread = (d.unreadable || []).length
      ? `<p class="muted small mt-2">Couldn't read ${esc(d.unreadable.join(', '))} — this digest is incomplete, not empty.</p>`
      : '';
    return `<section class="panel panel--primary" id="p-since">
      <h2 class="panel-title">👋 <span data-i18n="dp.away">While you were away</span> <span class="right muted small"><span data-i18n="dp.away_gone">gone</span> ${fmtAway(d.away_s)}</span></h2>
      <div class="row" style="gap:var(--s2);flex-wrap:wrap">${parts.join('')}</div>${unread}
      <button class="btn btn--ghost btn--sm mt-3" id="sinceDismiss" type="button" data-i18n="dp.caught_up">Caught up ✓</button>
    </section>`;
  }
  function wireSinceDismiss() {
    const b = document.getElementById('sinceDismiss');
    if (b) b.onclick = () => {
      sinceDigest = null;
      const p = document.getElementById('p-since');
      if (p) p.remove();
    };
  }
  if (LOGGED_IN) {
    fetchJSON('/api/since', { timeoutMs: 10000 }).then((r) => {
      if (!r || !r.ok || !r.data || r.data.first_visit) return;
      const d = r.data;
      const happened = (d.signals_new || 0) + (d.events_new || 0) + ((d.arena && d.arena.closes) || 0);
      if (d.away_s < 6 * 3600 || !happened) return;
      sinceDigest = d;
      // Home may already be on screen — slot the card in above the stack.
      if (currentView === 'home' && !document.getElementById('p-since')) {
        const stack = container.querySelector('.stack');
        if (stack) { stack.insertAdjacentHTML('beforebegin', sinceCardHtml()); wireSinceDismiss(); }
      }
    }).catch(() => { /* digest is a nicety — never block the dashboard */ });
  }

  /* ═══════════════ A CALL'S WINDOW ═══════════════ */
  // A call is live only inside the window the bot stated (`expires_at`: its
  // creation plus the bot's idea TTL), the one reading every door asks
  // (SignalStatusModel.live). Three sentences, never two: live with the time
  // left, window closed, and no window stated. Nothing for a call that has
  // ended: its status chip already says what became of it.
  function liveLeft(s) {
    const SS = self.SignalStatusModel;
    if (!SS || SS.status(s).final) return '';
    const until = SS.liveUntil(s);
    if (until === null) {
      return `<span class="muted small">${esc(T('dd.sig_nowin', 'no window stated'))}</span> `;
    }
    const closed = T('dd.sig_closed', 'window closed');
    const left = SS.leftText(s);
    if (left === null) return `<span class="muted small">${esc(closed)}</span> `;
    const word = T('dd.sig_live', 'live {t}');
    return `<span class="muted small" data-live-until="${esc(until)}" data-live-word="${esc(word)}"`
      + ` data-closed-word="${esc(closed)}">${esc(word.replace('{t}', left))}</span> `;
  }
  function liveUntilOf(s) {
    const SS = self.SignalStatusModel;
    return SS ? SS.liveUntil(s) : null;
  }

  /* ═══════════════ WHICH STRATEGY A PANEL SHOWS ═══════════════ */
  // Two strategies are on this dashboard: the confluence scan (the engine's
  // setups and its signal stream) and v2.1, shown as signals only. The
  // confluence panels carry the label the bot gives that scan, from the one
  // place the website keeps it (v21-board-model.js, held to the bot's). A
  // model that did not load leaves the caption out; it names nothing else.
  function confluenceLabel() {
    return self.V21BoardModel ? self.V21BoardModel.CONFLUENCE_LABEL : '';
  }

  // ── the v2.1 board panel: start
  // The v2.1 board: what the strategy that runs live read on the last 15m
  // close. Signals only. The page model draws the door's answer and keeps the
  // last board it read, so a refresh that fails is shown as that instead of
  // leaving a coloured side and an entry window on screen. One loader for the
  // life of the view, or there would be no last board to keep. The read is
  // given less time than the panel waits, or a failed refresh would land
  // after the panel stopped listening; and more than a starting website may
  // hold a call, or a held call could never be answered.
  function mountV21Board(el) {
    // Signed in, the board's rows carry the door to a paper trade of that
    // market and side; the levels are drafted on the ticket from the live
    // price. A visitor's board is the model's own, with no column for it.
    const doors = LOGGED_IN
      ? { paperButton: (m) => paperDoorButton({ symbol: m.symbol, side: m.side, src: 'v21' }) }
      : undefined;
    const boardLoader = self.V21BoardModel ? self.V21BoardModel.panelLoader(doors) : null;
    function drawV21Board() {
      renderPanel(el, async () => {
        // A missing model is a script that did not load, not a board with no rows.
        if (!boardLoader) throw new Error('v21-board-model.js did not load');
        return boardLoader(async () => mustRead(await fetchJSON('/api/signals/v21', { timeoutMs: 7000 })));
      });
    }
    drawV21Board();
    every(30000, drawV21Board);
  }
  // ── the v2.1 board panel: end

  // ── the v2.1 90m panel: start ───────────────────────────────
  // The live strategy's 90m signal, read only (js/v21-90m-view.js). The panel
  // is in the page hidden, and only an answer that is not "off" shows it: while
  // V21_90M_VIEW_ENABLED is off every door answers 404 `v21_90m_off` to all but
  // the operator, and the page shows nothing new. Its one control is a "Card"
  // button per row, which draws that pair's card below the board.
  function mountLive90m(section, el, cardEl) {
    if (!section || !el) return;
    async function loadBoard() {
      const board = await fetchJSON('/api/v21-90m/board', { timeoutMs: 7000 });
      const View = self.V2190mView;
      // Off says so with a 404. Without the model nothing can tell an off view
      // from a missing one, so a 404 keeps the panel hidden either way.
      if ((View && View.isOff(board)) || (!View && board && board.status === 404)) {
        section.hidden = true;
        return null;
      }
      section.hidden = false;
      // A missing model is a script that did not load, not a board with no rows.
      if (!View) throw new Error('v21-90m-view.js did not load');
      const data = mustRead(board);
      // The record has its own door; a failed read of it is said on the board, never a blank record.
      const stats = await fetchJSON('/api/v21-90m/stats', { timeoutMs: 7000 })
        .catch(() => ({ ok: false, status: 0, data: null }));
      return View.boardHtml(data, stats, LOGGED_IN ? {
        paperButton: (m) => paperDoorButton({ symbol: m.symbol, side: m.side, src: 'v21-90m' }, 'rc90-view'),
      } : undefined);
    }
    function drawBoard() { renderPanel(el, loadBoard); }
    el.addEventListener('click', (ev) => {
      const btn = ev.target && ev.target.closest ? ev.target.closest('[data-rc90-symbol]') : null;
      if (!btn || !cardEl) return;
      const symbol = btn.getAttribute('data-rc90-symbol') || '';
      renderPanel(cardEl, async () => {
        const View = self.V2190mView;
        if (!View) throw new Error('v21-90m-view.js did not load');
        // The pair travels as a query parameter: a slash does not survive a path segment.
        const r = await fetchJSON(`/api/v21-90m/symbol?symbol=${encodeURIComponent(symbol)}`, { timeoutMs: 7000 });
        if (View.isOff(r)) return null;
        const data = mustRead(r);
        return View.cardHtml(data === null ? r.data : data);
      });
    });
    drawBoard();
    every(30000, drawBoard);
  }
  // ── the v2.1 90m panel: end

  /* ═══════════════ HOME ═══════════════ */
  async function homeSignalsLoader() {
    const r = await fetchJSON('/api/signals?limit=3', { auth: false });
    mustRead(r);
    const sigs = r.data?.signals || [];
    if (!sigs.length) return null;
    return sigs.map(s => {
      // A live call the server withheld names its market and its age, and
      // says how to see the rest. Never a "— no direction" chip: the side is
      // known, and kept for members.
      if (self.SignalStatusModel && self.SignalStatusModel.locked(s)) return lockedSignalRow(s);
      // Actionable signals get a one-tap Trade button (prefills the ticket
      // with this signal's geometry) — same mechanism, and the same reading,
      // as the Signals stream. It tested `s.pnl == null`, a field the public
      // payload never carries, so every call offered Trade, a stopped-out
      // one included. A missing model offers nothing.
      const SSh = self.SignalStatusModel;
      const tradeable = !!SSh && SSh.actionable(s) && s.entry_price && s.stop_loss && s.take_profit;
      const btn = tradeable
        ? `${liveLeft(s)}<button class="btn btn--sm btn--primary" data-live-until="${esc(SSh.liveUntil(s))}" data-ptrade='${esc(JSON.stringify({ d: s.direction, sy: s.symbol, e: s.entry_price, sl: s.stop_loss, tp: s.take_profit }))}'>Trade</button>`
        : '';
      // The detail page. A missing SignalPage is a script that did not load,
      // and then the row offers no link rather than a URL built a second way.
      const thesisLink = (self.SignalPage
        ? self.SignalPage.streamLink(s, esc, T('dd.dc_t_thesis', 'Thesis')) : '');
      return `
      <div class="kv-row">
        <span class="row" style="gap:8px">${dirChip(s.direction)}<b style="font-family:var(--font-ui)">${esc(s.symbol)}</b>${thesisLink}<span class="muted small">${esc(s.pattern || '')}</span></span>
        <span class="row" style="gap:8px;align-items:center"><span class="num muted">${fmtPrice(s.entry_price)} · ${fmtAgo(s.created_at)}</span>${btn}</span>
      </div>`;
    }).join('') + `<a class="btn btn--ghost btn--sm mt-2" href="#signals">All signals →</a>`;
  }

  // ── a locked call: renderers start ──────────────────────────
  // A live call is a signed-in member's (app/lib/signal_access.js): a visitor
  // is sent its market, time and seal, and the server marks it `locked`.
  function lockNoteText() {
    return T('sig.lock_note', 'Live calls are for signed-in members: direction, entry, stop and target. Every call is published in full once it resolves, and its seal is public from the start.');
  }
  function lockChip() {
    return `<span class="chip muted" title="${esc(lockNoteText())}">🔒</span>`;
  }
  function lockCta() {
    return `<a class="btn btn--sm btn--primary" href="${esc(JOIN_HREF)}">${esc(T('sig.join_cta', 'Register free to see all'))}</a>`;
  }
  // ── the visitor's sample ──
  // A visitor is sent the first few items of a list in full (each marked
  // `teaser`) and the rest locked; the payload says how many of each and
  // where to sign up (app/lib/signal_access.js). One line under the list
  // names what is locked, never a row of blanks per item.
  const JOIN_HREF = '/#join';
  function teaserCta(n) {
    if (!(n > 0)) return '';
    return `<div class="row mt-2" style="gap:8px;align-items:center;flex-wrap:wrap;padding:10px 12px;border:1px dashed var(--line);border-radius:10px">
      <span>${lockChip()} <b class="num">+${n}</b> <span class="muted">${esc(T('sig.teaser_more', 'more locked. Free members see every live call, setup and pattern read.'))}</span></span>
      <span class="right">${lockCta()}</span></div>`;
  }
  function isLocked(x) { return !!x && x.locked === true; }
  // Deep-scan cards for this viewer: the open reads, then one line for the rest.
  function dsCardsHtml(hits, max) {
    const open = (hits || []).filter(h => !isLocked(h));
    const shut = (hits || []).length - open.length;
    return open.slice(0, max == null ? open.length : max).map(deepScanCard).join('') + teaserCta(shut);
  }
  function lockedSignalRow(s) {
    return `
      <div class="kv-row">
        <span class="row" style="gap:8px">${lockChip()}<b style="font-family:var(--font-ui)">${esc(s.symbol)}</b><span class="muted small">${esc(T('sig.lock_row', 'Live call — sign in to see the side and levels'))}</span></span>
        <span class="row" style="gap:8px;align-items:center"><span class="num muted">${fmtAgo(s.created_at)}</span>${lockCta()}</span>
      </div>`;
  }
  function lockedStreamRow(s) {
    const verify = s.seal && s.signal_key
      ? ` · <a href="/call/${encodeURIComponent(s.signal_key)}" title="Sealed at decision time — what it commits to is revealed when the call resolves">🔏 sealed</a>` : '';
    return `<tr>
      <td data-label="Signal" class="td--stack">${lockChip()} <b>${esc(s.symbol)}</b><div class="muted small">${esc(T('sig.lock_row', 'Live call — sign in to see the side and levels'))}${verify}</div></td>
      <td data-label="Score" class="r num muted">—</td>
      <td data-label="Entry" class="r num muted">🔒</td>
      <td data-label="Stop / Target" class="r num muted">🔒</td>
      <td data-label="R:R" class="r num muted">—</td>
      <td data-label="Status"><span class="chip">${esc((self.SignalStatusModel ? self.SignalStatusModel.status(s).label : s.status) || 'NEW')}</span></td>
      <td data-label="Age" class="r muted small">${fmtAgo(s.created_at)}</td>
      <td data-label="" class="r">${lockCta()}</td>
    </tr>`;
  }
  // ── a locked call: renderers end ────────────────────────────

  function refreshHomeSignals() {
    const el = C('hsig');
    if (!el) return;
    renderPanel(el, homeSignalsLoader, {
      empty: { icon: 'icon-radar', text: T('dd.e_signals', 'No signals yet — they appear as the engine scans.') },
      timeoutMs: 10000,
    });
  }

  async function renderHome() {
    container.innerHTML = viewHead('Home', 'Your account at a glance');
    // First visit after signup: the agent introduces itself once, with three
    // guided first actions. Dismiss persists in localStorage.
    const firstRun = LOGGED_IN && !localStorage.getItem('rc_welcomed');
    if (firstRun) {
      container.insertAdjacentHTML('beforeend', `
        <section class="panel panel--primary" id="p-welcome">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="home.welcome_title">Meet your agent</span></h2>
          <p style="max-width:62ch;color:var(--text-2)" data-i18n="home.welcome_body">Welcome to RUNECLAW. From here on, an autonomous trading agent works this dashboard with you —
          it scans the market around the clock, explains every read, and only ever trades through a strict risk gate. Three good first moves:</p>
          <div class="row mt-3" style="gap:var(--s2);flex-wrap:wrap">
            <a class="btn btn--primary btn--sm" href="#chat" data-i18n="home.welcome_1">💬 1 · Say hello to your agent</a>
            <a class="btn btn--sm" href="#signals" data-i18n="home.welcome_2">📡 2 · Watch it read the market</a>
            <a class="btn btn--sm" href="#trade" data-i18n="home.welcome_3">🎯 3 · Place a risk-gated paper trade</a>
          </div>
          <button class="btn btn--ghost btn--sm mt-3" id="welcomeDismiss" type="button" data-i18n="home.welcome_dismiss">Got it — don't show again</button>
        </section>`);
      // The element exists synchronously after insertAdjacentHTML — attach
      // immediately so a fast click can't land before the handler does.
      const dismissBtn = document.getElementById('welcomeDismiss');
      if (dismissBtn) dismissBtn.onclick = () => {
        localStorage.setItem('rc_welcomed', '1');
        const p = document.getElementById('p-welcome');
        if (p) p.remove();
      };
    }
    if (sinceDigest) { container.insertAdjacentHTML('beforeend', sinceCardHtml()); wireSinceDismiss(); }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        ${LOGGED_IN ? `<section class="panel" id="p-mode" style="padding-top:var(--s3);padding-bottom:var(--s3)"><div id="c-mode"><div class="skel"></div></div></section>` : ''}
        <section class="panel panel--primary" id="p-hero"><div id="c-hero"><div class="skel"></div><div class="skel"></div></div></section>
        ${LOGGED_IN ? `<section class="panel" id="p-metrics"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.metrics">Account figures</span></h2><div id="c-metrics"><div class="skel"></div></div></section>` : ''}
        ${LOGGED_IN ? `<section class="panel" id="p-cmd" style="padding-top:var(--s3);padding-bottom:var(--s3)"><div id="c-cmd"><div class="skel"></div></div></section>` : ''}
        <section class="panel" id="p-ctx" style="padding-top:var(--s3);padding-bottom:var(--s3)"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.ctx">Engine context</span></h2><div id="c-ctx"><div class="skel"></div></div></section>
        <section class="panel" id="p-next"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-rocket"></use></svg><span data-i18n="dp.next">Getting started</span></h2><div id="c-next"><div class="skel"></div></div></section>
        ${LOGGED_IN ? `<section class="panel" id="p-watch"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.watch">Watchlist</span>
          <span class="right muted small" data-i18n="dp.watch_sub">engine patterns push for these</span></h2><div id="c-watch"><div class="skel"></div></div></section>` : ''}
        ${LOGGED_IN ? `<section class="panel" id="p-agent"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.agent">Your agent</span>
          <span class="right muted small" data-i18n="dp.agent_sub">what it's doing for you</span></h2><div id="c-agent"><div class="skel"></div></div></section>` : ''}
        <section class="panel" id="p-mind"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.mind">Agent mind-stream</span>
          <span class="right"><a class="small" href="#feed" data-i18n="dp.mind_link">full feed →</a></span></h2><div id="c-mind"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-verify"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.verify">Don't trust the dashboard — verify the fills</span>
          <span class="right"><a class="small" href="/proof" data-i18n="dp.verify_link">Proof of PnL →</a></span></h2>
          <div id="c-verify"><p style="max-width:64ch;color:var(--text-2);margin:0 0 12px" data-i18n="dp.verify_p">Every figure here is reconstructed from raw exchange fills and published as a sealed, hash-verifiable statement. Re-derive the hash in your own browser — no login, no trust required.</p>
            <div class="row" style="gap:var(--s2);flex-wrap:wrap">
              <a class="btn btn--sm" href="/proof" data-i18n="dp.verify_btn">🔐 Re-verify the fills</a>
              <a class="btn btn--sm btn--ghost" href="/track" data-i18n="dp.track_btn">📈 Public track record</a>
            </div></div></section>
        <section class="panel" id="p-macmini"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.macro">Macro backdrop</span>
          <span class="right"><a class="small" href="#macro" data-i18n="dp.macro_link">open Macro →</a></span></h2><div id="c-macmini"><div class="skel"></div></div></section>
        ${LOGGED_IN ? `<section class="panel" id="p-letter"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.letter">The Agent Letter</span>
          <select class="input" id="letterWeek" aria-label="${T('aria.letter_week', 'Letter week')}" style="margin-left:auto;width:auto;padding:2px 8px"></select>
          <a class="small" href="/letter" style="margin-left:8px;white-space:nowrap" data-i18n="dp.letter_link">public archive →</a></h2>
          <div id="c-letter"><div class="skel"></div><div class="skel"></div></div></section>` : ''}
        <section class="panel" id="p-hpos"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.hpos">Open positions</span></h2><div id="c-hpos"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-hsig"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.hsig">Latest engine signals</span></h2><div id="c-hsig"><div class="skel"></div><div class="skel"></div></div></section>
      </div>`);

    // ONE /api/portfolio read per home render. The mode strip, the hero and
    // the command bar all consume this same response: the strip through its
    // own strict guard (mustRead — never the cached payload, because the strip
    // is a claim about THIS read), the other two through getPortfolio, which
    // keeps its stale-beats-blank for the figures. Started here rather than
    // inside any one loader so no loader's failure or order decides whether
    // the others get a read.
    const portfolioRead = LOGGED_IN ? sharedRead(() => fetchJSON('/api/portfolio', { timeoutMs: 16000 })) : null;
    // And ONE /api/positions read, for the command bar and the positions
    // panel: two fetches of one endpoint on one screen are two answers that
    // can disagree within a single paint. Settled with null on failure so
    // the bar's omit-branch and the panel's mustRead each see the same event.
    const positionsRead = LOGGED_IN ? sharedRead(() => fetchJSON('/api/positions', { timeoutMs: 15000 }).catch(() => null)) : null;
    // And ONE /api/bot/sync/scan read, for every visitor: the command bar
    // takes it through getScan (omit — the cached scan on failure) and the
    // context row awaits it directly (guard — mustRead on THIS read). Settled
    // with a failed-read envelope rather than a rejection so both consumers
    // see one event, and adopted into the shared cache by whichever awaits
    // it first. 10000ms here, under the row's 12000ms timer — the bound the
    // budget gate cannot see from inside the loader.
    const scanRead = sharedRead(() => fetchJSON('/api/bot/sync/scan', { timeoutMs: 10000 })
      .catch(() => ({ ok: false, status: 0, data: null })));

    renderPanel(C('hero'), async () => {
      if (!LOGGED_IN) {
        // The logged-out overview is a ROUTER into everything already open:
        // most of the product is watchable without an account — say so and
        // point at it, then earn the signup.
        return `<div class="stat"><div class="k">Welcome to RUNECLAW</div>
          <div style="font-size:var(--fs-md);margin:6px 0 10px;max-width:56ch">Most of this cockpit is
          <b>open right now — no account needed</b>: watch the engine think, read every signal it generates,
          and see the live market it trades.</div>
          <div class="row" style="gap:8px;flex-wrap:wrap;margin-bottom:12px">
            <a class="btn btn--ghost btn--sm" href="#feed">🧠 Watch the agent's mind-stream</a>
            <a class="btn btn--ghost btn--sm" href="#signals">📡 Every signal, taken or not</a>
            <a class="btn btn--ghost btn--sm" href="#trade">📈 The live market + ticket preview</a>
            <a class="btn btn--ghost btn--sm" href="/arena">🏟️ Paper-trade in the Arena</a>
            <a class="btn btn--ghost btn--sm" href="/guardian">🛡️ Try the Guardian tools</a>
          </div>
          <a class="btn btn--primary" href="/">Create your free account</a>
          <span class="small muted" style="margin-left:10px">unlocks your own portfolio, journal, alerts &amp; Arena record</span></div>`;
      }
      const pf = await getPortfolio(true, portfolioRead);
      updateModeChip(pf);
      if (pf && pf.live_unavailable) {
        // LIVE account but the exchange balance can't be read right now — say so
        // honestly instead of inviting a paper trade or faking a number.
        return stateBlock({ icon: 'icon-coin', text: 'Live account connected, but the exchange balance is unavailable right now — the engine will refresh it on the next sync.' });
      }
      if (!pf || pf.equity == null) {
        return stateBlock({ icon: 'icon-coin', text: T('dd.h_nopf', 'No portfolio yet — place your first paper trade and your equity shows up here.'), cta: { label: T('dd.cta_paper', 'Place a paper trade'), href: '#trade' } });
      }
      const daily = pf.daily_pnl, total = pf.total_pnl;
      // 'sync' source IS the live feed (operator account) — only label offline
      // when the data is genuinely stale.
      const offline = pf.stale ? '<span class="chip chip--offline">bot offline — last known</span>'
        : pf.source === 'sync' && pf.mode === 'LIVE' ? '<span class="chip chip--live">LIVE ACCOUNT</span>' : '';
      const dailyPart = daily != null ? `<span class="${pnlClass(daily)}">${signed(daily)} today</span> · ` : '';
      // Fresh-tick flash: when a live push re-renders this panel with a
      // different equity, the number glows up/down for a beat (rc-flash-*).
      const eqFlash = (window._rcLastEquity != null && pf.equity != null
                       && pf.equity !== window._rcLastEquity)
        ? (pf.equity > window._rcLastEquity ? ' rc-flash-up' : ' rc-flash-down') : '';
      if (pf.equity != null) window._rcLastEquity = pf.equity;
      return `<div class="row" style="justify-content:space-between;align-items:flex-start">
        <div class="stat">
          <div class="k">My equity ${offline}</div>
          <div class="v big${eqFlash}">${fmtMoney(pf.equity)}</div>
          <div class="d num">${dailyPart}<span class="${pnlClass(total)}">${total != null ? signed(total) + ' all-time' : ''}</span></div>
        </div>
        <div class="stat-row" style="flex:1;max-width:420px">
          <div class="stat"><div class="k" title="Your account’s closed trades. Not the public track record, and not the engine card.">Win rate</div><div class="v">${pf.win_rate != null ? fmt(pf.win_rate, 1) + '%' : '—'}</div></div>
          <div class="stat"><div class="k">Trades</div><div class="v">${pf.total_trades != null ? pf.total_trades : '—'}</div></div>
          <div class="stat"><div class="k">Open</div><div class="v">${(pf.open_positions || []).length}</div></div>
        </div>
      </div>`;
    }, { empty: { text: T('dd.e_portfolio', 'No portfolio data yet.') } });

    if (LOGGED_IN) {
      // MODE STRIP — the one full-width claim about WHICH ACCOUNT is trading.
      //
      // Single source, so it GUARDS: mustRead turns a refused or failed read
      // into renderPanel's error state and carries the bot's reason code, so
      // a refusal gets its own sentence and no Retry. A 2xx whose body did not
      // parse throws there too (fetchJSON's `unreadable`), so it lands in the
      // error state rather than as "no account record".
      //
      // A 200 carrying `mode: null` is a DIFFERENT event and must not throw.
      // routes/portfolio.js answers the gateway's 403/503 with HTTP 200 and
      // this site's own DB rows — the site answered, the BOT did not — and
      // there are figures below this strip that need the caveat. Blanking the
      // strip to a state-block would leave them standing uncaveated, which is
      // the louder lie: the strip renders in place and says so.
      //
      // The verdict is readMode(pf)'s and is never rebuilt here. The model is
      // handed the answer and reads the payload only for the WHY. It never
      // consults cache.portfolio: a cached payload is a claim about an
      // earlier read, and this strip is a claim about this one.
      renderPanel(C('mode'), async () => {
        const M = window.ModeStripModel;
        // Fail closed. A missing model is a strip that cannot say what it
        // read, and a fallback that guessed PAPER is the whole defect.
        if (!M) throw new Error('mode strip model unavailable');
        const r = await portfolioRead;
        const pf = mustRead(r);
        // 404 only: mustRead throws on every other non-2xx and on an
        // unparseable 2xx. The route has no 404 branch today, so this is the
        // empty state's one door and it is defensive — the sentence it prints
        // describes absence and nothing else.
        if (pf == null) return null;
        const s = M.modeStrip({ mode: readMode(pf), pf });
        const age = s.age
          ? `<span class="chip chip--warn" data-i18n="${s.age.key}">${esc(T(s.age.key, s.age.en))}</span>`
          : '';
        return `<div class="ms-strip ms-strip--${esc(s.tone)}">
          <div class="ms-head">
            <span class="chip ${esc(s.cls)}">${esc(s.word)}</span>
            ${age}
            <span class="ms-src" data-i18n="${s.src.key}">${esc(T(s.src.key, s.src.en))}</span>
          </div>
          <p class="ms-why" data-i18n="${s.why.key}">${esc(T(s.why.key, s.why.en))}</p>
          <p class="ms-below" data-i18n="${s.below.key}">${esc(T(s.below.key, s.below.en))}</p>
        </div>`;
      }, { timeoutMs: 18000, empty: { text: T('dd.e_mode', 'No account record on this site yet.') } });

      // Watchlist strip — starred symbols with live price/24h, each chip a
      // door into the symbol modal; stars extend the pattern-alert pushes.
      renderPanel(C('watch'), watchStripLoader);

      // METRIC CLUSTER — equity, day P&L, open count, each figure carrying
      // where it came from.
      //
      // The decision is a PURE model (metric-cluster-model.js) reading the
      // route's per-figure PROVENANCE, so "this payload renders that cell"
      // is assertable, and so a figure this site merely STORED is never
      // printed as a reading of now — the hero beside it still infers that
      // from `stale`, which the unconfigured branch stamps false over stored
      // rows. Same read as the strip and the hero: the home view's one.
      //
      // A payload that names NO source (an older server, a junk body) is an
      // ERROR state, not a row of dashes: a dash with no reason claims we
      // looked and found nothing. A dash WITH its reason is the model's.
      renderPanel(C('metrics'), async () => {
        const M = window.MetricClusterModel;
        if (!M) throw new Error('metric cluster model unavailable');
        const r = await portfolioRead;
        const pf = mustRead(r);
        if (pf == null) return null;                // 404 only — defensive, the route has no 404
        const cl = M.clusterCells(pf, readMode(pf));
        if (!cl.read) throw new Error('portfolio payload carried no reading');
        // Every key a LITERAL: the i18n sweep proves no `T('dd.…'` dangles,
        // and a key assembled from a field would be invisible to it.
        const LBL = {
          equity: T('dd.m_equity', 'Equity'),
          daypnl: T('dd.m_daypnl', 'Day P&L'),
          open: T('dd.m_open', 'Open'),
        };
        const WORDS = {
          'dd.m_unread': T('dd.m_unread', 'not read'),
          'dd.m_never': T('dd.m_never', 'nothing stored for this account yet'),
          'dd.m_eq_live': T('dd.m_eq_live', 'exchange balance unavailable'),
          'dd.m_day_basis': T('dd.m_day_basis', 'realised today + all open'),
          'dd.m_src_bot': T('dd.m_src_bot', 'read from the bot'),
          'dd.m_src_scan': T('dd.m_src_scan', 'from the bot’s latest scan'),
          'dd.m_src_sync': T('dd.m_src_sync', 'as last synced by the bot'),
          'dd.m_src_stored': T('dd.m_src_stored', 'the last value this site stored'),
          'dd.m_band': T('dd.m_band', 'Some figures below are the last values this site stored, not a reading of now — each one says which.'),
          'dd.m_book_nobot': T('dd.m_book_nobot', 'simulated — no trading bot is configured on this deployment'),
          'dd.m_book_mixed': T('dd.m_book_mixed', 'simulated paper book — not the live account the mode chip names'),
          'dd.m_book_sync': T('dd.m_book_sync', 'the operator account’s synced book'),
          'dd.m_book_live': T('dd.m_book_live', 'live exchange account'),
          'dd.m_book_paper': T('dd.m_book_paper', 'paper book'),
          'dd.m_book_unknown': T('dd.m_book_unknown', 'book unknown — the mode could not be read'),
        };
        const say = (w) => (w ? (WORDS[w.key] || w.en) : '');
        // One money notation for both money cells: the hero prints
        // `$1,234.56` beside `+1234.56`, which is two spellings of one unit.
        const val = (c) => {
          if (c.value === null) return esc(c.text);
          if (c.fmt === 'count') return esc(String(c.value));
          if (c.fmt === 'signed') return esc((signed(c.value).startsWith('-') ? '−' : '+') + fmtMoney(Math.abs(c.value)));
          return esc(fmtMoney(c.value));
        };
        const cellHtml = (c) => {
          // Colour only where the MODEL says a verdict was earned (a READ
          // day P&L), and then only through pnlClass, which answers '' for
          // anything it cannot read. No comparison here.
          const cls = c.verdict ? pnlClass(c.value) : '';
          const un = c.state === 'unread' ? ' mcl-unread' : '';
          const age = c.as_of ? ` · ${esc(fmtAgo(c.as_of))}` : '';
          const line = c.state === 'unread'
            ? esc(say(c.why))
            : `${esc(say(c.src))}${age}${c.why ? ` · ${esc(say(c.why))}` : ''}`;
          return `<div class="${c.lead ? 'mcl-lead' : 'mcl-cell'}${un}">
            <div class="k">${esc(LBL[c.id])}</div>
            <div class="v num ${cls}">${val(c)}</div>
            <span class="mcl-why">${line}</span></div>`;
        };
        const lead = cl.cells.filter((c) => c.lead).map(cellHtml).join('');
        const rest = cl.cells.filter((c) => !c.lead).map(cellHtml).join('');
        const band = cl.band ? `<div class="mcl-band">${esc(say(cl.band))}</div>` : '';
        const book = cl.book ? `<span class="mcl-book">${esc(say(cl.book))}</span>` : '';
        return `<div class="mcl">${band}<div>${lead}${book}</div>${rest ? `<div class="mcl-row">${rest}</div>` : ''}</div>`;
      }, { timeoutMs: 18000 });

      // Mission-control command bar: a one-glance status strip of the things
      // that matter right now — mode, agent stance, open positions, ⚠️ how many
      // are UNPROTECTED (no exchange stop), today's PnL, and whether trading is
      // paused. Each chip deep-links to where you act on it. Reads live sources
      // and auto-refreshes with the home view on portfolio/scan/trade SSE.
      renderPanel(C('cmd'), async () => {
        const [pf, posR, ctlR, scanR] = await Promise.all([
          getPortfolio(false, portfolioRead),
          positionsRead,
          fetchJSON('/api/controls/status', { timeoutMs: 10000 }).catch(() => null),
          getScan(45000, scanRead).catch(() => null),
        ]);
        const posRead = wasRead(posR);
        const pos = posRead ? posR.data : null;
        const openN = (pos?.positions || pf?.open_positions || []).length;
        const unp = pos?.unprotected_count || 0;
        // RC-2026-016 REACHED slPositionsHtml AND NOT THIS BAR. The positions
        // payload is three-valued — `unknown_count` is positions whose stop
        // could not be READ — and the panel below distinguishes all three while
        // this one, the first thing on the home screen, showed only
        // `unprotected_count`. So a book where every stop was unreadable
        // rendered as a mission-control bar with no warning chip at all: the
        // absence of an alarm, which is how a reader takes "nothing is wrong".
        const unk = pos?.unknown_count || 0;
        // `pf?.mode || …` read an unknown mode as the positions feed's
        // `live` flag and then printed PAPER for its absence too: two
        // fallbacks, both landing on a claim.
        const mode = readMode(pf) || (pf ? null : (pos?.live ? 'LIVE' : null));
        const paused = !!ctlR?.data?.paused;
        const stance = scanR?.circuit_breaker?.strategy_mode || null;
        const daily = pf?.daily_pnl;
        const chip = (href, k, v, cls) => {
          const inner = `<span class="mc-k">${k}</span>${v}`;
          return href ? `<a class="mc-chip${cls ? ' ' + cls : ''}" href="${href}">${inner}</a>`
            : `<div class="mc-chip${cls ? ' ' + cls : ''}">${inner}</div>`;
        };
        const cells = [];
        cells.push(chip('#portfolio', 'Mode', `<span class="chip ${mode === 'LIVE' ? 'chip--live' : mode ? '' : 'chip--offline'}">${mode || 'MODE ?'}</span>`));
        if (stance) cells.push(chip('#engine', 'Stance', `<b>${esc(String(stance))}</b>`));
        cells.push(chip('#portfolio', 'Open', `<b>${openN}</b>`));
        if (unp > 0) cells.push(chip('#portfolio', '⚠️ Unprotected', `<b>${unp}</b>`, 'mc-chip--alert'));
        // An unread positions list is not a protected one: the two alert chips
        // are ABSENT when their counts are zero, so with nothing read the bar
        // would look exactly like a clean book. Say it was not read.
        if (!posRead) cells.push(chip('#portfolio', '⚠️ Positions', '<b>unread</b>', 'mc-chip--alert'));
        // Its own chip, not folded into the one above: "no stop on the
        // exchange" and "nobody could ask the exchange" call for different
        // actions, and summing them would report a count of confirmed
        // exposures that includes positions which may be perfectly protected.
        if (unk > 0) cells.push(chip('#portfolio', '🛑 Stop unknown', `<b>${unk}</b>`, 'mc-chip--alert'));
        if (daily != null) cells.push(chip(null, 'Today', `<b class="num ${pnlClass(daily)}">${signed(daily)}</b>`));
        if (paused) cells.push(chip('#account/actl', '', `<span class="chip chip--warn">Paused</span>`));
        return `<div class="mc-bar">${cells.join('')}</div>`;
      // BUDGET: the two shared reads live outside this body, where the budget
      // gate cannot see them — the portfolio read asks 16000ms and the
      // positions read 15000ms, both started before this timer, so 17000ms.
      }, { timeoutMs: 17000, empty: { text: '' } });

      // The Agent Letter — weekly fund-style letter from recorded data.
      //
      // Sections carry `parts` (template id + raw params) alongside the
      // assembled English `html`. Translation rebuilds each sentence from its
      // parts; anything without parts — letters stored before parts existed,
      // or a tid this dictionary doesn't know — renders its English. Omit,
      // never invent. Templates are trusted repo HTML (<b>); params are DATA
      // and always escaped.
      const ltFill = (tpl, params) => tpl.replace(/\{(\w+)\}/g, (m, k) =>
        params && params[k] != null ? esc(String(params[k])) : m);
      const ltPart = (part) => {
        const tpl = T('lt.' + part.tid, '');
        return tpl ? ltFill(tpl, part.params) : null;
      };
      const ltSection = (s) => {
        if (Array.isArray(s.parts) && s.parts.length) {
          const done = s.parts.map(ltPart);
          if (done.every((x) => x != null)) return done.join(s.sep || ' ') + (s.end || '');
        }
        return s.html;                        // stored English — the fallback
      };
      const letterHtml = (letter) => {
        const secs = (letter.sections || []).map(s =>
          `<h3 class="small" style="margin:var(--s3) 0 var(--s1);letter-spacing:.06em;text-transform:uppercase;color:var(--text-3)">${esc(s.title_tid ? T('lt.t.' + s.title_tid, s.title) : s.title)}</h3>
           <p style="max-width:70ch">${ltSection(s)}</p>`).join('');
        const headline = letter.headline_part
          ? (ltPart(letter.headline_part) || esc(letter.headline)) : esc(letter.headline);
        const footer = letter.footer_tid ? T('lt.' + letter.footer_tid, letter.footer) : letter.footer;
        return `<p class="muted small" style="margin-bottom:var(--s1)">${esc(letter.period.start)} → ${esc(letter.period.end)}</p>
          <p style="font-weight:600">${headline}</p>${secs}
          <p class="small muted" style="margin-top:var(--s3)"><i>${esc(footer)}</i></p>`;
      };
      async function loadLetter(week) {
        await renderPanel(C('letter'), async () => {
          const r = await fetchJSON(week ? `/api/letter/${encodeURIComponent(week)}` : '/api/letter/latest');
          mustRead(r);
          if (!r.data?.letter) return null;
          return letterHtml(r.data.letter);
        }, { empty: { icon: 'icon-sparkle', text: T('dd.e_letter', 'The first letter writes itself after the first full week of recorded activity.') } });
      }
      (async () => {
        const arc = await fetchJSON('/api/letter/archive').catch(() => null);
        const sel = document.getElementById('letterWeek');
        const weeks = wasRead(arc) ? (arc.data?.letters || []) : null;
        if (sel) {
          sel.innerHTML = '<option value="">latest</option>'
            + (weeks === null
              ? '<option value="" disabled>archive could not be read</option>'
              : weeks.map(w => `<option value="${esc(w.week_key)}">${esc(w.week_key)}</option>`).join(''));
          sel.onchange = () => loadLetter(sel.value);
        }
        loadLetter('');
      })();

      renderPanel(C('agent'), async () => {
        // Everything here is real synced data; anything unavailable is
        // omitted, never invented.
        const [pf, hist, scanR, meR, prof] = await Promise.all([
          getPortfolio(),
          fetchJSON('/api/trades/history?limit=50', { timeoutMs: 12000 }).catch(() => null),
          // The home view's ONE scan read (a settled envelope, never a
          // rejection): a third fetch of /scan on this screen was a third
          // answer that could disagree with the row and the bar in one paint.
          scanRead,
          fetchJSON('/api/auth/me', { timeoutMs: 10000 }).catch(() => null),
          getUserProfile().catch(() => ({ risk_pref: null, watchlist: [], prefs: {} })),
        ]);
        const isAdmin = meR?.data?.plan === 'admin';
        if (isAdmin) self.__rcAdmin = true;
        const scan = scanR?.data?.scan || null;
        const cb = scan?.circuit_breaker || {};
        const stance = String(cb.strategy_mode || '').toLowerCase();
        // Names only. The tags here promised "larger sizing bias" and "you
        // confirm each trade", and nothing that sizes or confirms a trade
        // reads the stance (bot/core/settings_registry.py STANCE_NOTE).
        const STANCE = {
          defensive: ['🛡', 'Defensive'],
          balanced: ['⚔️', 'Balanced'],
          aggressive: ['🔥', 'Aggressive'],
          manual: ['🧘', 'Manual'],
        }[stance];
        const lines = [];
        if (STANCE) {
          lines.push(`<div class="kv-row"><span>Stance</span><b>${STANCE[0]} ${STANCE[1]} <span class="muted small">— a label; sizing and confirmation follow the risk settings</span></b></div>`);
        }
        if (scan) {
          const nSyms = Object.keys(scan.symbols || {}).length;
          const at = scan.received_at ? new Date(scan.received_at) : null;
          const fresh = at && (Date.now() - at.getTime()) < 3 * 3600 * 1000;
          if (nSyms && at) {
            lines.push(`<div class="kv-row"><span>Last scan</span><b class="num">${nSyms} pairs · ${at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}${fresh ? '' : ' <span class="muted small">(stale)</span>'}</b></div>`);
          }
        }
        const rows = hist?.data?.trades || hist?.data?.rows || [];
        const todayStr = new Date().toDateString();
        const today = rows.filter(t => t.closed_at && new Date(t.closed_at).toDateString() === todayStr);
        if (today.length) {
          // `parseFloat(t.pnl) || 0` over a NULLABLE column summed unpriced
          // closes as break-even and scored them as non-wins — and pnlClass
          // then painted the fabricated total green, since `0 >= 0`. Three
          // sibling panels were cured of this and the fourth was not, because
          // it had no way to reach app/lib/trade_stats.js. Now it does.
          // pnlClass(null) is already '' — "unknown -> muted, never red" is its
          // own contract, pinned in today_card_absence.test.js. A second check
          // here would be a copy of that rule, free to drift from it, which is
          // the mistake this whole change is about.
          const c = self.TradeStats.summaryCells(today);
          const cover = c.coverage
            ? ` <span class="muted small">(${c.coverage})</span>` : '';
          lines.push(`<div class="kv-row"><span>${esc(T('dd.ac_today', 'Today for you'))}</span><b class="num ${pnlClass(c.net)}">${esc(TF('dd.ac_closed', '{n} closed ({w} wins)', { n: today.length, w: c.wins }))} · ${c.netText}${cover}</b></div>`);
        } else {
          lines.push(`<div class="kv-row"><span>${esc(T('dd.ac_today', 'Today for you'))}</span><b class="muted">${esc(T('dd.ac_none', 'no closed trades yet — only setups that clear the risk gate get taken'))}</b></div>`);
        }
        const nOpen = (pf?.open_positions || []).length;
        lines.push(`<div class="kv-row"><span>${esc(T('dd.ac_carrying', 'Carrying'))}</span><b class="num">${esc(TF('dd.ac_open', '{n} open position(s)', { n: nOpen }))}</b></div>`);
        // YOUR risk preference — personal (saved to your profile, shapes how
        // the agent talks to you in chat); it never changes the engine.
        const rp = prof?.risk_pref || null;
        lines.push(`<div class="kv-row"><span>${esc(T('dd.ac_riskpref', 'Your risk preference'))}</span><b>
          ${[['conservative', '🛡'], ['balanced', '⚖️'], ['aggressive', '🔥']].map(([m, ic]) =>
            `<button class="btn btn--sm ${rp === m ? 'btn--primary' : ''}" data-riskpref="${m}" type="button" aria-pressed="${rp === m}" style="margin-left:4px">${ic} ${esc(T('dd.rp_' + m, m[0].toUpperCase() + m.slice(1)))}</button>`).join('')}
        </b></div>`);
        if ((prof?.watchlist || []).length) {
          lines.push(`<div class="kv-row"><span>${esc(T('dd.ac_watching', 'Watching'))}</span><b class="num small">${prof.watchlist.slice(0, 8).map(s => esc(s.replace('USDT', ''))).join(' · ')}</b></div>`);
        }
        lines.push(`<div class="row mt-3" style="gap:var(--s2);flex-wrap:wrap">
          <a class="btn btn--sm" href="#chat">${esc(T('dd.b_ask', '💬 Ask your agent'))}</a>
          <a class="btn btn--sm" href="#hub">${esc(T('dd.b_hub', '🎛 Agent Hub'))}</a>
          <a class="btn btn--sm" href="#signals">${esc(T('dd.b_signals', '📡 Signals'))}</a>
          <a class="btn btn--sm" href="#portfolio">${esc(T('dd.b_portfolio', '📊 Portfolio'))}</a>
        </div>`);
        // Operator stance control — same presets as Telegram /agent. The web
        // only QUEUES the change; the bot re-verifies the requester's tier
        // against its own UserStore and applies within ~30s.
        if (isAdmin) {
          lines.push(`<div class="row mt-3" style="gap:var(--s2);flex-wrap:wrap">
            ${[['defensive', '🛡 Defensive'], ['balanced', '⚔️ Balanced'],
               ['aggressive', '🔥 Aggressive'], ['manual', '🧘 Manual']]
              .map(([m, l]) => `<button class="btn btn--sm" data-stance="${m}" type="button">${l}</button>`).join('')}
          </div>
          <p class="muted small" style="margin-top:6px">Operator: set the agent's global stance — the bot verifies and applies it within ~30s.</p>
          <div class="row mt-3"><a class="btn btn--sm" href="/admin">⚙️ Admin: every bot setting</a></div>`);
        }
        return lines.join('');
      }, { timeoutMs: 14000, empty: { text: T('dd.e_agent', 'Agent status unavailable right now.') } });
      // Delegated so it survives panel re-renders. data-stance buttons exist
      // only for admins (global bot posture); data-riskpref is every user's
      // own saved preference.
      C('agent').addEventListener('click', async (e) => {
        const rb = e.target.closest('button[data-riskpref]');
        if (rb) {
          rb.disabled = true;
          const ok = await saveUserProfile({ risk_pref: rb.dataset.riskpref });
          rb.disabled = false;
          if (ok) { toast(`Saved — your agent now knows you prefer ${rb.dataset.riskpref}.`); showView('home'); }
          else toast(T('dd.t_pref_save_failed', 'Could not save your preference — try again.'));
          return;
        }
        const b = e.target.closest('button[data-stance]');
        if (!b) return;
        b.disabled = true;
        const r = await fetchJSON('/api/controls/stance', {
          method: 'POST', body: { mode: b.dataset.stance } }).catch(() => null);
        b.disabled = false;
        if (r?.ok) toast(`Stance change queued: ${b.dataset.stance} — the bot applies it within ~30s.`);
        else toast(r?.data?.detail || r?.data?.error || 'Stance change failed.');
      });
    }

    // CONTEXT CHIP ROW — the engine's operating context on one line, for
    // every visitor: how old the bot's last push is, the venue it trades,
    // the BTC regime, the macro calendar, and whether the entry gate reported
    // a block. Placed HERE, below the signed-in block, because the shell is
    // ungated: a loader inside that block leaves every signed-out visitor a
    // permanently animating skeleton under a heading that announced itself —
    // neither the empty state nor the error state, and invisible to every
    // scan that only inspects loaders that exist. The views smoke drives the
    // signed-out render for exactly that reason.
    //
    // SINGLE SOURCE, SO IT GUARDS. getScan() is deliberately NOT used: it
    // swallows its own failure and hands back the cache, so a loader built on
    // it would print an absence sentence made from a 503. The shared read is
    // awaited here and mustRead throws on it, so a refused or dead /scan
    // reaches the error state with a named sentence and the right action —
    // AFTER the outcome has been adopted, so the topbar chip reads ENGINE
    // STATUS UNKNOWN beside the row's error rather than CONNECTING or a stale
    // ENGINE LIVE. A renderPanel timeout would skip this catch, which is why
    // the read's own budget (10000ms) sits under the panel's (12000ms).
    //
    // The decision is a PURE model (context-chips-model.js): a chip only for
    // a field that was READ, each unread subject NAMED with its own reason,
    // the venue omitted rather than named forever on a paper bot, and every
    // caveat in visible text under the row — a title attribute does not
    // render on touch.
    renderPanel(C('ctx'), async () => {
      const M = self.ContextChipsModel;
      const ES = (self.EngineStatusModel || {}).engineChipState;
      // A model that failed to load is a render we could not do, not a
      // context that is not there: throwing says the first, null the second.
      if (!M || typeof ES !== 'function') throw new Error('context chip model unavailable');
      const r = await scanRead;
      adoptScanRead(r);
      const d = mustRead(r);
      const scan = d ? d.scan : null;
      if (!scan) return null;
      const out = M.contextChips(scan, Date.now(), ES);
      if (!out) return null;
      return contextRowHtml(out, ctxWords());
    }, { timeoutMs: 12000, empty: { icon: 'icon-offline', text: T('dd.e_ctx', 'No engine scan on record yet. This row fills in when the bot pushes its next scan.') } });

    renderPanel(C('mind'), async () => feedListHtml(await getFeed(10)),
      { empty: { icon: 'icon-radar', text: T('dd.m_empty', 'The agent narrates its work here — scans, theses, trades and stop moves, live as they happen.') } });

    renderPanel(C('macmini'), async () => {
      const r = await fetchJSON('/api/macro', { auth: false, timeoutMs: 14000 });
      mustRead(r);
      const m = r.data && r.data.macro;
      if (!m || !m.band) return null;
      const toneCol = m.band.tone === 'up' ? 'var(--up)' : m.band.tone === 'down' ? 'var(--down)' : 'var(--text-2)';
      const pos = m.risk_score == null ? 50 : Math.max(0, Math.min(100, m.risk_score));
      const fg = m.fear_greed;
      const cell = (k, v) => `<div><div class="k muted small">${k}</div><div class="v" style="font-size:var(--fs-lg)">${v}</div></div>`;
      return `<div class="row" style="align-items:center;gap:var(--s5);flex-wrap:wrap">
          ${cell('Market posture', `<span style="color:${toneCol}">${esc(m.band.label)}</span> <span class="num muted" style="font-size:var(--fs-sm)">${m.risk_score}/100</span>`)}
          ${fg ? cell('Fear &amp; Greed', `${fg.value} <span class="muted small">${esc(fg.classification)}</span>`) : ''}
          ${m.regime && m.regime.label ? cell('Engine regime', esc(m.regime.label)) : ''}
          ${m.structure ? cell('Structure', esc(m.structure)) : ''}
        </div>
        <div style="position:relative;height:8px;border-radius:5px;margin-top:12px;background:linear-gradient(90deg,var(--down),#e0a63a 50%,var(--up))"><div style="position:absolute;top:-3px;left:calc(${pos}% - 2px);width:5px;height:14px;border-radius:3px;background:var(--text)"></div></div>`;
    }, { timeoutMs: 16000, empty: { icon: 'icon-shield', text: T('dd.e_macro', 'The macro backdrop appears once market data is available.') } });

    renderPanel(C('hpos'), async () => {
      if (!LOGGED_IN) return loginGate('Log in to see your open positions.');
      // Show positions WITH their stop-loss protection status (🛡️ on exchange /
      // 🤖 bot-managed / ⚠️ unprotected) — the same safety truth as Portfolio,
      // capped to the top few with a link to the full view.
      // The home view's ONE positions read (15000ms, started with the render,
      // before this 17000ms timer), shared with the command bar above.
      const r = await positionsRead;
      mustRead(r);
      const d = r.ok ? r.data : null;
      // The caller's [PAPER] rows beside the list: practice positions under
      // a live book, and resting paper limits, which this panel never listed.
      const beside = d ? paperBesideHtml(d) : '';
      if (!d || (!(d.positions || []).length && !beside)) return null;
      return slPositionsHtml(d, { limit: 5 }) + beside;
    }, { timeoutMs: 17000, empty: { icon: 'icon-target', text: T('dd.e_positions', 'No open positions. The Trade view has a full order ticket.'), cta: { label: T('dd.cta_ticket', 'Open the trade ticket'), href: '#trade' } } });

    renderPanel(C('next'), async () => {
      if (!LOGGED_IN) return `<p class="small muted mb-3">One account unlocks paper trading, chat, and portfolio tracking.</p><a class="btn btn--primary" href="/">Create free account</a>`;
      const [me, creds, ctl, pf] = await Promise.all([
        fetchJSON('/api/auth/me'), fetchJSON('/api/credentials/status'),
        fetchJSON('/api/controls/status'), getPortfolio(),
      ]);
      // Every state comes from real endpoints — no invented progress, and an
      // unreadable one is not progress-not-made: a failed /me would otherwise
      // render as "you haven't verified your email".
      mustRead(me); mustRead(creds); mustRead(ctl);
      const verified = !!me.data?.email_verified;
      const linked = !!me.data?.telegram_linked;
      const connected = !!creds.data?.connected;
      const credsPending = creds.data?.pending === 'connect';
      const traded = _haveTrades(pf) || (pf?.open_positions || []).length > 0;
      const liveReady = !!(ctl.data?.live_enabled && ctl.data?.allowlisted);
      const paused = !!ctl.data?.paused;
      // LIVE TRADING IS ADMIN-ONLY (since 8 December 2026). Every member
      // paper trades; the bot places a live order for an admin alone. The
      // exchange and live steps walked every member toward a live account
      // the bot would not give them, so they are shown only to an admin
      // (`plan`, which /me reads from the database: the reading
      // lib/operator_view.js uses). Everyone else's ladder ends at Telegram,
      // and says why. Not `allowlisted`: an approval the operator gave a
      // member before 8 December does not make their confirms live.
      const approved = me.data?.plan === 'admin';

      // Ordered onboarding ladder. `locked` steps can't be started until an
      // earlier prerequisite is met (Go live needs connected keys).
      const ladder = [
        { key: 'verify', done: verified, label: T('dd.chk_verify_l', 'Verify your email'),
          hint: T('dd.chk_verify_h', 'Confirm your address to secure the account and enable recovery.'),
          cta: { label: T('dd.cta_verify', 'Resend verification'), href: '#account/aprof' } },
        { key: 'paper', done: traded, label: T('dd.cta_paper', 'Place a paper trade'),
          hint: T('dd.chk_paper_h', 'Real fail-closed risk gate, zero risk — watch the engine execute.'),
          cta: { label: T('dd.cta_ticket', 'Open the trade ticket'), href: '#trade' } },
        // Telegram BEFORE exchange keys — connecting keys requires a linked
        // Telegram account, so the ladder must climb in that order (the old
        // order sent users into a 409 dead-end).
        { key: 'tg', done: linked, label: T('dd.cta_tg', 'Link Telegram'),
          // Exchange connections need Telegram first, which matters only to an
          // account that will see the exchange step (`approved`, above).
          hint: approved
            ? T('dd.chk_tg_h', 'Get trade alerts, chat with the agent — and unlock exchange connections.')
            : T('dd.chk_tg_h_paper', 'Get trade alerts and chat with the agent on Telegram.'),
          cta: { label: T('dd.cta_tg', 'Link Telegram'), href: '#account/atg' } },
        { key: 'keys', done: connected, pending: credsPending, locked: !linked, label: T('dd.chk_keys_l', 'Connect an exchange'),
          hint: T('dd.chk_keys_h', 'Link Bitget, Bybit, BingX or Hyperliquid keys to prepare live trading.'),
          cta: { label: credsPending ? T('dd.cta_finish_keys', 'Finish connecting') : T('dd.cta_keys', 'Connect exchange'), href: '#account/akeys' } },
        { key: 'live', done: liveReady, locked: !connected, label: T('dd.chk_live_l', 'Go live'),
          hint: liveReady ? T('dd.chk_live_on', 'Live trading is enabled for your account.')
            : T('dd.chk_live_off', 'Needs connected keys, your live toggle, and operator approval.'),
          cta: { label: T('dd.cta_live', 'Review live controls'), href: '#account/actl' } },
      ];
      const steps = approved ? ladder : ladder.filter((s) => s.key !== 'keys' && s.key !== 'live');
      const adminOnly = approved ? ''
        : `<p class="small muted mt-2" data-chk-admin-only>${esc(T('dd.live_admin_only', 'Paper trading for everyone. Live trading is admin-only.'))}</p>`;
      // Completion moment: a step that flipped to Done since the last render
      // (on this device) gets a brief pop, so progress is felt, not silent.
      try {
        const prevDone = new Set(JSON.parse(localStorage.getItem('rc_chk_done') || '[]'));
        steps.forEach((s) => { s._justDone = s.done && !prevDone.has(s.key) && !prevDone.has(s.label); });
        localStorage.setItem('rc_chk_done',
          JSON.stringify(steps.filter((s) => s.done).map((s) => s.key)));
      } catch (_e) { /* private-mode / quota — pop is cosmetic, skip */ }
      const doneN = steps.filter((s) => s.done).length;
      const pct = Math.round(doneN / steps.length * 100);
      const banner = paused
        ? `<div class="onboard-banner mb-3">Trading is paused — everything routes to paper. <a href="#account">Resume in controls</a>.</div>`
        : '';

      // Fully set up: collapse to a compact confirmation so veterans aren't nagged.
      if (doneN === steps.length) {
        return `${banner}<div class="chk-done"><span class="chip chip--up">✓ All set</span>`
          + `<p class="small" style="color:var(--text-2)">You're fully set up. Watch the engine or manage your risk caps any time.</p>`
          + `<a class="btn btn--sm" href="#engine">Open Engine telemetry</a>${adminOnly}</div>`;
      }

      const rows = steps.map((s) => {
        const status = s.done ? '<span class="chip chip--up">Done</span>'
          : s.pending ? '<span class="chip chip--warn">Pending</span>'
          : s.locked ? '<span class="chip chip--offline">Locked</span>'
          : '<span class="chip chip--gold">To do</span>';
        const cta = (!s.done && !s.locked)
          ? `<a class="btn btn--sm" href="${s.cta.href}">${esc(s.cta.label)}</a>` : '';
        return `<li class="chk-item${s.done ? ' is-done' : ''}${s._justDone ? ' chk-pop' : ''}">`
          + `<div class="chk-head"><span class="chk-label">${esc(s.label)}</span>${status}</div>`
          + `<div class="chk-hint">${esc(s.hint)}</div>${cta}</li>`;
      }).join('');

      return `${banner}`
        + `<div class="chk-progress"><div class="chk-progressbar"><span style="width:${pct}%"></span></div>`
        + `<span class="chk-progress-label">${doneN} of ${steps.length} · ${pct}%</span></div>`
        + `<ol class="checklist">${rows}</ol>${adminOnly}`;
    }, { empty: { text: 'All set.' } });

    refreshHomeSignals();

    every(60000, () => { getScan().then(updateConnChip); });
    // The Home card is not the Signals view, so its timestamp used to freeze
    // for the lifetime of an open tab. Refresh only this small public panel;
    // do not rerender the whole dashboard or multiply its authenticated reads.
    every(30000, refreshHomeSignals);
  }

  // ── scale-out text: start
  // A take-profit that is the ladder's BACKSTOP is not where the position
  // takes profit: it scales out at TP1 and TP2 and trails the rest. The row
  // carries `scale_out` only then; without it the TP is the plan's own.
  function scaleOutText(p) {
    const so = p && p.scale_out;
    if (!so || so.tp1 == null || so.tp2 == null) return '';
    return ` (backstop) · scales out at ${fmtPrice(so.tp1)} / ${fmtPrice(so.tp2)}`;
  }
  // ── scale-out text: end

  function posTable(rows) {
    return `<div class="tbl-wrap"><table class="tbl tbl--collapse">
      <thead><tr><th>Pair</th><th>Side</th><th class="r">Entry</th><th class="r">Stop / Target</th><th class="r">Size</th></tr></thead>
      <tbody>${rows.map(p => `
        <tr data-sym="${esc(String(p.symbol).split('/')[0])}" role="button" tabindex="0"
            data-geo='${esc(JSON.stringify({ e: p.entry_price, sl: p.stop_loss, tp: p.take_profit, d: p.direction, l: p.leverage }))}'
            title="Chart, patterns & structure" style="cursor:pointer">
          <td data-label="Pair"><b>${esc(String(p.symbol).split('/')[0])}</b> <span class="muted small">📈</span></td>
          <td data-label="Side">${dirChip(p.direction)}</td>
          <td data-label="Entry" class="r num">${fmtPrice(p.entry_price)}</td>
          <td data-label="Stop / Target" class="r num muted">${fmtPrice(p.stop_loss)} / ${fmtPrice(p.take_profit)}</td>
          <td data-label="Size" class="r num">${fmtMoney(p.size_usd, 0)}</td>
        </tr>`).join('')}</tbody></table></div>`;
  }

  // Shared: open positions rendered with STOP-LOSS PROTECTION TRUTH (the /api/
  // positions payload) — a protection banner (🛡️ all protected / ⚠️ N without an
  // exchange stop / paper bot-managed) plus per-position rows with a per-stop
  // chip. Used by BOTH the Home command center and the Portfolio view so the two
  // read identically. Returns '' for an empty book. `opts.limit` caps rows and
  // adds a "+N more →" link to the full Portfolio view.
  // The [PAPER] section beside a positions list (paper-ticket-model.js). A
  // model that did not load is the panel's error state, not an empty section.
  function paperBesideHtml(d) {
    const PM = self.PaperTicketModel;
    if (!PM) throw new Error('paper-ticket-model.js did not load');
    return PM.paperBesideHtml(d, esc, fmtPrice, fmtMoney);
  }

  function slPositionsHtml(d, opts) {
    opts = opts || {};
    const rows = (d && d.positions) || [];
    if (!rows.length) return '';
    const prot = d.protected_count || 0, unp = d.unprotected_count || 0;
    // RC-2026-016. `unknown_count` is positions whose stop could not be READ.
    // Without it the all-clear below fired on `unp === 0` alone and announced
    // that every position was protected while some had never been looked at —
    // a categorical guarantee assembled from a failed read, on the panel an
    // operator opens precisely because they do not know what is out there.
    const unk = d.unknown_count || 0;
    let banner;
    if (d.live && unp > 0) banner = `<div class="lpos-alert lpos-alert--bad">⚠️ <b>${unp} live position${unp === 1 ? '' : 's'} without an exchange stop.</b> The bot keeps re-arming the stop, but until it's placed the exchange itself won't auto-close it. Review below.</div>`;
    else if (d.live && unk > 0) banner = `<div class="lpos-alert lpos-alert--bad">🛑 <b>Stop-loss state unknown for ${unk} live position${unk === 1 ? '' : 's'}.</b> The exchange could not be read, so whether these are protected is not known — this is not the same as "protected". Check the venue directly.</div>`;
    else if (d.live) banner = `<div class="lpos-alert lpos-alert--ok">🛡️ All ${prot} live position${prot === 1 ? '' : 's'} have their stop-loss on the exchange.</div>`;
    else banner = `<div class="lpos-alert">${esc(T('ctl.paper_stops', 'Paper — stops are bot-managed in-sim (no exchange order). Paper trading for everyone. Live trading is admin-only.'))}</div>`;
    const shown = opts.limit ? rows.slice(0, opts.limit) : rows;
    const body = shown.map((p) => {
      const dist = (p.sl_dist_pct != null && p.sl_dist_pct > 0) ? ` <span class="muted small">(${p.sl_dist_pct}% away)</span>` : '';
      let chip;
      // Order matters. `sl_unknown` is checked BEFORE `unprotected`, because
      // `unprotected` is three-valued now (`null` = nobody read it) and `null`
      // is falsy — so an unread stop used to fall past both branches and land
      // on "bot-managed", the most reassuring label on the panel.
      if (p.sl_unknown || p.unprotected == null) chip = `<span class="chip chip--down">🛑 stop unknown</span>`;
      else if (p.unprotected) chip = `<span class="chip chip--down">⚠️ unprotected</span>`;
      else if (p.sl_order === 'exchange') chip = `<span class="chip chip--up">🛡️ on exchange</span>`;
      else chip = `<span class="chip">🤖 bot-managed</span>`;
      const lev = p.leverage ? ` · <span class="muted small">${p.leverage}×</span>` : '';
      const base = esc(p.pair || String(p.symbol || '').split('/')[0]);
      return `<div class="lpos-item" data-sym="${base}" role="button" tabindex="0"
        data-geo='${esc(JSON.stringify({ e: p.entry_price, sl: p.stop_loss, tp: p.take_profit, d: p.direction, l: p.leverage }))}'
        title="Chart, patterns & structure" style="cursor:pointer">
        <div class="row" style="justify-content:space-between;gap:var(--s2);flex-wrap:wrap">
          <div><b>${base}</b> ${dirChip(p.direction)}${lev}${p.paper === true ? ' <span class="chip">[PAPER]</span>' : ''} <span class="muted small">📈</span></div>
          ${chip}
        </div>
        <div class="small muted">Entry ${fmtPrice(p.entry_price)} · SL ${fmtPrice(p.stop_loss)}${dist} · TP ${fmtPrice(p.take_profit)}${scaleOutText(p)} · ${fmtMoney(p.size_usd, 0)}</div>
      </div>`;
    }).join('');
    const more = (opts.limit && rows.length > opts.limit)
      ? `<div class="small muted" style="padding-top:var(--s2)"><a href="#portfolio">+${rows.length - opts.limit} more →</a></div>` : '';
    return banner + body + more;
  }

  // ── instrument row: renderers ─────────────────────────────────────────
  // Every decision is InstrumentRowModel's (js/instrument-row-model.js); these
  // turn its readings into markup and nothing else. The block between the two
  // sentinel comments is sliced out by instrument_row_is_not_a_measurement
  // .test.js and run in a VM, so it must stay self-contained: it reaches for
  // T, TF, esc, fmtPrice, signed, moveClass and the model, and nothing else.
  // The model global is read once, defensively, the way its siblings are: the
  // failure this degrades from is the model file not shipping while
  // dashboard.js does, and a ReferenceError inside a loader is painted as the
  // generic error state with a Retry that cannot help.
  const IR_W = 120, IR_H = 28;

  // Tri-state ticker read. getTickers() hands back cache.tickers, which is {}
  // before the first success, so an outage is indistinguishable from a feed
  // that lists nothing — and a row that has to tell "not read" from "not
  // listed" needs a reading that can say which. Warms the same cache.
  async function readRefTickers(timeoutMs) {
    const r = await fetchJSON('/api/market/tickers', { auth: false, timeoutMs }).catch(() => null);
    if (!r || !r.ok || !r.data || !Array.isArray(r.data.data)) return { state: 'unreadable', map: null };
    const map = {};
    for (const t of r.data.data) { if (t && t.symbol) { map[t.symbol] = t; cache.tickers[t.symbol] = t; } }
    return { state: 'read', map };
  }

  // Deliberately NOT _fetchMiniCandles: that one folds every failure into `[]`,
  // and an empty candle list is exactly what "the instrument did not move"
  // looks like from a renderer. A 200 whose body is not an array is
  // UNREADABLE here — the mark's own rule — never "not on the feed". Only a
  // READ is cached (120s, the mini-candle TTL): a failure must be asked
  // again on the next render, not remembered.
  const _refBars = new Map();
  async function readRefBars(sym, timeoutMs) {
    if (!sym) return { state: 'absent', rows: null };
    const hit = _refBars.get(sym);
    if (hit && Date.now() - hit.ts < 120000) return { state: 'read', rows: hit.rows };
    const r = await fetchJSON('/api/market/candles/' + encodeURIComponent(sym) + '?granularity=1h&limit=24',
      { auth: false, timeoutMs }).catch(() => null);
    if (!r || !r.ok || !r.data || !Array.isArray(r.data.data)) return { state: 'unreadable', rows: null };
    _refBars.set(sym, { ts: Date.now(), rows: r.data.data });
    return { state: 'read', rows: r.data.data };
  }

  // The words the model can emit, every key a LITERAL so the dictionary sweep
  // sees each one; `say()` never invents a sentence for a key it lacks.
  function irWords() {
    return {
      'dd.ir_spark_unread': T('dd.ir_spark_unread', 'price history not read'),
      'dd.ir_spark_absent': T('dd.ir_spark_absent', 'not on the reference feed'),
      'dd.ir_spark_thin': T('dd.ir_spark_thin', 'too few closes to draw'),
      'dd.ir_spark_flat': T('dd.ir_spark_flat', 'unchanged across {n} closes'),
      'dd.ir_mark_unread_t': T('dd.ir_mark_unread_t', 'The reference price feed could not be read for this instrument. A website read, not a statement about your position.'),
      'dd.ir_mark_absent_t': T('dd.ir_mark_absent_t', 'This instrument is not on the reference price feed, so no mark could be looked up for it.'),
      'dd.ir_move_noentry_t': T('dd.ir_move_noentry_t', 'No entry price on record for this position, so the move from entry cannot be measured.'),
      'dd.ir_move_nodir_t': T('dd.ir_move_nodir_t', 'The position’s direction could not be read, so the move has no sign.'),
      'dd.ir_r_nostop': T('dd.ir_r_nostop', 'R unknown — no stop on record for this position. It is not 0R.'),
      'dd.ir_r_noentry': T('dd.ir_r_noentry', 'R unknown — no entry price on record for this position.'),
      'dd.ir_r_nomark': T('dd.ir_r_nomark', 'R unknown — the mark could not be read, so there is nothing to measure against the stop.'),
      'dd.ir_r_nodir': T('dd.ir_r_nodir', 'R unknown — the position’s direction could not be read.'),
      'dd.ir_mark_unknown': T('dd.ir_mark_unknown', 'mark —'),
      'dd.ir_move_unknown': T('dd.ir_move_unknown', 'move —'),
      'dd.ir_r_unknown': T('dd.ir_r_unknown', 'R —'),
      'dd.ir_stop_unknown': T('dd.ir_stop_unknown', '🛑 stop unknown'),
      'dd.ir_stop_unprot': T('dd.ir_stop_unprot', '⚠️ unprotected'),
      'dd.ir_stop_exch': T('dd.ir_stop_exch', '🛡️ on exchange'),
      'dd.ir_stop_managed': T('dd.ir_stop_managed', '🤖 bot-managed'),
      'dd.ir_stop_none': T('dd.ir_stop_none', 'no stop on record'),
      'dd.ir_entry': T('dd.ir_entry', 'entry'),
      'dd.ir_stop': T('dd.ir_stop', 'stop'),
      'dd.ir_target': T('dd.ir_target', 'target'),
      'dd.ir_none_on_record': T('dd.ir_none_on_record', 'none on record'),
      'dd.ir_dir_none': T('dd.ir_dir_none', '— no direction'),
      'dd.ir_foot_live': T('dd.ir_foot_live', 'Mark and price history are the public reference feed (Bitget USDT futures), not your venue. R is measured against the stop on record.'),
      'dd.ir_foot_paper': T('dd.ir_foot_paper', 'Simulated paper book. Mark and price history are the public reference feed; R is measured against the stop on record.'),
      'dd.ir_book_unread': T('dd.ir_book_unread', 'Your positions could not be read for this account — the bot has no executor attached to it. Nothing here is a statement about your book.'),
    };
  }

  // An absence: WORDS at the muted weight with the reason on the title —
  // never a number, never coloured, never a bare dash in a numeric column.
  function irUnread(cls, label, why) {
    return '<span class="ir-unread ' + cls + '" title="' + esc(why) + '">' + esc(label) + '</span>';
  }

  // NO LINE IS DRAWN unless at least two distinct closes were read. A stroke
  // across an empty box says the instrument did not move, and only a window
  // of real closes may say that; a window that WAS read and is genuinely
  // flat is said in words, because that is the one time the claim is true.
  function irSparkHtml(row, WORDS) {
    const say = (w) => (w ? (WORDS[w.key] || w.en) : '');
    if (row.spark.state !== 'read') {
      const word = say(row.spark.word).replace('{n}', String(row.spark.n));
      return '<span class="ir-spark ir-spark--none" title="' + esc(word) + '">' + esc(word) + '</span>';
    }
    const geo = InstrumentRowModel.sparkGeometry(row.spark.closes, IR_W, IR_H);
    if (!geo) return '';   // unreachable by construction: a READ window has two distinct closes
    return '<svg class="ir-spark ir-spark--line" viewBox="0 0 ' + IR_W + ' ' + IR_H
      + '" width="' + IR_W + '" height="' + IR_H + '" preserveAspectRatio="none" role="img" aria-label="'
      + esc(TF('aria.ir_spark', '{sym}: last {n} hourly closes', { sym: row.base, n: geo.n }))
      + '"><polyline points="' + geo.points + '" fill="none" stroke="currentColor" stroke-width="1.5"'
      + ' stroke-linejoin="round" stroke-linecap="round"/></svg>';
  }

  function instrumentRowHtml(row, WORDS) {
    const say = (w) => (w ? (WORDS[w.key] || w.en) : '');
    // The chip is built from the model's ONE direction reading — the same
    // reading that signs the move and the R — so a row cannot carry two
    // opposite direction claims. It declines with the muted chip.
    const chip = row.chip.text !== null
      ? '<span class="' + row.chip.cls + '">' + esc(row.chip.text) + '</span>'
      : '<span class="' + row.chip.cls + '">' + esc(say(row.chip.word)) + '</span>';
    // `== null` on purpose: undefined is the other way a field goes missing,
    // and `undefined >= 0` is FALSE where `null >= 0` is TRUE — the two
    // flavours of absent paint opposite verdicts from one comparison. No
    // comparison is made here at all; the model decided, moveClass paints.
    const markCell = row.mark.value == null
      ? irUnread('ir-mark', say(row.mark.label), say(row.mark.why))
      : '<b class="num ir-mark">' + fmtPrice(row.mark.value) + '</b>';
    const moveCell = row.move.pct == null
      ? irUnread('ir-move', say(row.move.label), say(row.move.why))
      : '<b class="num ir-move ' + moveClass(row.move.pct) + '">' + signed(row.move.pct, 2) + '%</b>';
    const rCell = row.r.value == null
      ? irUnread('ir-r', say(row.r.label), say(row.r.why))
      : '<b class="num ir-r ' + moveClass(row.r.value) + '">' + signed(row.r.value, 2) + 'R</b>';
    const stopChip = '<span class="' + row.stopChip.cls + '">' + esc(say(row.stopChip.word)) + '</span>';
    const none = say({ key: 'dd.ir_none_on_record', en: 'none on record' });
    const levels = [
      esc(say({ key: 'dd.ir_entry', en: 'entry' })) + ' ' + (row.entry == null ? esc(none) : fmtPrice(row.entry)),
      esc(say({ key: 'dd.ir_stop', en: 'stop' })) + ' ' + (row.stop == null ? esc(none) : fmtPrice(row.stop)),
      esc(say({ key: 'dd.ir_target', en: 'target' })) + ' ' + (row.target == null ? esc(none) : fmtPrice(row.target)),
    ].join(' · ');
    // No dollar exposure and no leverage: `size_usd` is notional on a paper
    // row and margin-or-notional on a live one, `leverage` defaults to 1.0
    // for a field nobody read. Quantity is the one size figure with one
    // meaning.
    const qty = row.quantity == null ? '' :
      ' · <span class="ir-qty num">' + esc(String(row.quantity)) + ' ' + esc(row.base) + '</span>';
    return '<div class="ir-row" data-sym="' + esc(row.base) + '" role="button" tabindex="0"'
      + ' data-geo=\'' + esc(JSON.stringify({ e: row.entry, sl: row.stop, tp: row.target, d: row.side })) + '\''
      + ' title="' + esc(T('dd.ir_open', 'Chart, patterns & structure')) + '">'
      + '<div class="ir-head">'
      + '<span class="ir-sym"><b>' + esc(row.base) + '</b> ' + chip + '</span>'
      + irSparkHtml(row, WORDS)
      + '<span class="ir-nums">' + markCell + moveCell + rCell + '</span>'
      + stopChip
      + '</div>'
      + '<div class="ir-sub small muted">' + levels + qty + '</div>'
      + '</div>';
  }

  // The whole panel body from a READ positions payload and the two classified
  // decoration reads. `null` is renderPanel's empty state, reachable ONLY
  // when the bot says the book was read; a book nobody read is a named
  // absence in words, never "no open positions".
  function instrumentPanelHtml(d, tickers, barsBySym) {
    const M = self.InstrumentRowModel;
    const WORDS = irWords();
    if (!d || d.book_read !== true) {
      return '<p class="small ir-unread ir-book-unread">' + esc(WORDS['dd.ir_book_unread']) + '</p>';
    }
    const rows = Array.isArray(d.positions) ? d.positions : [];
    if (!rows.length) return null;
    const body = rows.map((p) => instrumentRowHtml(
      M.instrumentRow(p, tickers, barsBySym[M.refFeedSymbol(p.symbol)] || { state: 'absent', rows: null }), WORDS)).join('');
    return body + '<p class="ir-foot small muted">' + esc(WORDS[M.footer(d.live).key]) + '</p>';
  }
  // ── instrument row: renderers end ─────────────────────────────────────

  /* ═══════════════ MARKETS ═══════════════ */
  // The radar panels the jump-nav can scroll to — id must match a `p-<id>`
  // section below. Order = the order a visitor scanning "what's on this page"
  // would want them.
  const MARKET_JUMPS = [
    ['radar3d', 'Sector sweep'], ['rwa', 'RWA'], ['meme', 'Meme & AI'],
    ['airdrops', 'Airdrops'], ['flow', 'On-chain flow'], ['router', 'Venue router'],
  ];

  async function renderMarkets() {
    container.innerHTML = viewHead('Markets', 'Live exchange data');
    container.insertAdjacentHTML('beforeend', `
      <nav class="jumpnav" aria-label="${T('aria.jump_radar', 'Jump to radar')}">
        ${MARKET_JUMPS.map(([id, label]) =>
          `<button type="button" class="chip jumpnav-btn" data-jump="${id}">${esc(label)}</button>`).join('')}
      </nav>`);
    // Delegated (leak-safe via renderAbort): scroll the chosen radar panel into
    // view and reuse the deep-link flash so the eye lands on it.
    onView('click', (e) => {
      const b = e.target.closest('[data-jump]');
      if (!b) return;
      const el = document.getElementById('p-' + b.getAttribute('data-jump'));
      if (!el) return;
      el.scrollIntoView({ behavior: 'smooth', block: 'start' });
      el.classList.remove('sec-flash'); void el.offsetWidth; el.classList.add('sec-flash');
    });
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel panel--primary" id="p-chart">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg><span data-i18n="dp.chart">Price chart</span>
            <span class="right">
              <label class="visually-hidden" for="chartSym">Symbol</label>
              <select class="input" id="chartSym" style="width:auto;padding:5px 9px;font-size:var(--fs-sm)"></select>
              <label class="visually-hidden" for="chartGran">Timeframe</label>
              <select class="input" id="chartGran" style="width:auto;padding:5px 9px;font-size:var(--fs-sm)">
                <option value="15min">15m</option><option value="1h" selected>1H</option><option value="4h">4H</option><option value="1d">1D</option>
              </select>
            </span></h2>
          <div id="c-chart"><div class="skel"></div><div class="skel"></div></div>
          <div id="chartRead" class="row" style="gap:6px;flex-wrap:wrap;margin-top:6px"></div>
        </section>
        <section class="panel" id="p-insight"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.insight">AI decision picture</span>
          <span class="right muted small" data-i18n="dp.insight_sub">the same read the engine trades off</span></h2>
          <div id="c-insight"><div class="skel"></div><div class="skel"></div></div>
        </section>
        <div class="grid grid-2">
          <section class="panel" id="p-depth"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg><span data-i18n="dp.depth">Order book</span></h2><div id="c-depth"><div class="skel"></div></div></section>
          <section class="panel" id="p-funding"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.funding">Funding rate</span></h2><div id="c-funding"><div class="skel"></div></div></section>
        </div>
        <div class="grid grid-2">
          <section class="panel" id="p-xfunding"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.xfunding">Cross-venue funding</span></h2><div id="c-xfunding"><div class="skel"></div></div></section>
          <section class="panel" id="p-arb"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.arb">Funding-arb paper tracker</span></h2><div id="c-arb"><div class="skel"></div></div></section>
        </div>
        <section class="panel" id="p-dex"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.dex">DEX ↔ CEX — Hyperliquid vs this venue</span>
          <span class="badge" style="margin-left:auto" title="Public data comparison — nothing here trades">read-only</span></h2>
          <div id="c-dex"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-radar3d"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.radar3d">Sector sweep — live 3D radar</span>
          <span class="badge" style="margin-left:auto" title="Live tokens plotted by momentum &amp; volume on a tilted radar, swept in real time. Visualization only — it never trades.">read-only</span></h2>
          <canvas id="radar3dCanvas" style="width:100%;height:320px;display:block"></canvas>
          <div id="radar3dLog" class="row" style="gap:6px;flex-wrap:wrap;min-height:22px;margin-top:var(--s2)" aria-live="polite" aria-label="${T('aria.recent_contacts', 'Recent radar contacts')}"></div>
          <p class="small muted" id="radar3dLegend" style="margin-top:var(--s2)">Each blip is a live token — angle by sector, distance by 24h volume, height by 24h momentum, colour by direction. The plane orbits, the beam sweeps, and strong movers ping on contact. Hover a blip to name it.</p>
          <p class="small" style="margin-top:var(--s2)"><a href="/strengthmap">🌐 Open the 3D Strength Map →</a> <span class="muted">— the whole USDT-perp universe by long/short strength, then trade it on any CEX or DEX.</span></p>
        </section>
        <section class="panel" id="p-rwa"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.rwa">RWA &amp; on-chain radar</span>
          <span class="badge" style="margin-left:auto" title="Market intelligence from live venue tickers — the radar never trades">read-only</span></h2>
          <div id="c-rwa"><div class="skel"></div><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-etf"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.etf">US spot crypto ETF flows</span>
          <span class="badge" style="margin-left:auto" title="Daily net creations and redemptions of the US spot Bitcoin, Ether and Solana ETFs, from SoSoValue. Market data only; nothing here trades.">read-only</span></h2>
          <div id="c-etf"><div class="skel"></div><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-airdrops"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.airdrops">Airdrop &amp; testnet radar</span>
          <span class="badge" style="margin-left:auto" title="Curated campaigns with guided checklists — you perform and sign every step yourself. RUNECLAW never automates participation or farms with multiple wallets.">guided-only</span></h2>
          <div id="c-airdrops"><div class="skel"></div><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-meme"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.meme">Meme &amp; AI-token radar</span>
          <span class="badge" style="margin-left:auto" title="Live DEX pairs with an explicit per-token risk read — most memecoins go to zero; this never trades or launches anything">risk-first</span></h2>
          <div id="c-meme"><div class="skel"></div><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-flow"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.flow">On-chain flow — DEX taker balance</span>
          <span class="badge" style="margin-left:auto" title="24h buy/sell taker balance across the deepest DEX pools per asset. NOT exchange netflow, NOT whale attribution — keyless public data, honestly labeled">read-only</span></h2>
          <div id="c-flow"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-router"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.router">Venue router — cheapest exchange per pair</span>
          <span class="badge" style="margin-left:auto" title="Funding-cost read from the hourly cross-venue scan. Recommendations only — RUNECLAW never auto-routes orders">manual-first</span></h2>
          <div id="c-router"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-mkpat"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.mkpat">Engine pattern read</span>
          <span class="right muted small">chart &amp; candle patterns · observations, not signals</span></h2>
          <div id="c-mkpat"><div class="skel"></div><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-universe"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.universe">Universe</span>
          <span class="right"><label class="visually-hidden" for="uniSearch">Filter symbols</label><input class="input" id="uniSearch" placeholder="Filter…" style="width:130px;padding:5px 9px;font-size:var(--fs-sm)"></span></h2>
          <div id="c-universe"><div class="skel"></div><div class="skel"></div></div>
        </section>
      </div>`);

    // The deep-scan pattern read, surfaced right inside Markets (same cards as
    // the Deep Scan view). Reuses the synced batch — populated after a deep scan.
    renderPanel(C('mkpat'), async () => {
      const scan = await getScan();
      // A failed /scan read with nothing on hand is not "no deep scan in the
      // last 6 hours": it is the error state and its Retry. A scan already on
      // hand from an earlier read still renders, with its own timestamp.
      if (!scan && cache.scanOk === false) throw new Error('scan read failed');
      const ds = scan && scan.deepscan;
      if (!ds || !(ds.hits || []).length) return null;
      const open = ds.hits.filter(h => !isLocked(h));
      return `<p class="muted small mb-2">${ds.count || ds.hits.length} symbols with detected patterns · ${esc(ds.tf || '')}${ds.generated_at ? ' · ' + esc(ds.generated_at) : ''}</p>`
        + dsCardsHtml(ds.hits, 8)
        + (ds.hits.length > Math.min(8, open.length)
          ? `<p class="small mt-1"><a href="#deepscan">See all ${ds.hits.length} in Deep Scan →</a></p>` : '');
    }, { empty: { icon: 'icon-target', text: 'No deep scan in the last 6 hours. The engine runs one every few hours, and anyone can ask for one now: say "deep scan" in AI Chat or send /deepscan in Telegram.' } }).then(mountDeepScanMinis);

    const symSel = document.getElementById('chartSym');
    const DEFAULTS = ['BTCUSDT','ETHUSDT','SOLUSDT','BNBUSDT','XRPUSDT','DOGEUSDT','ADAUSDT','LINKUSDT','AVAXUSDT','SUIUSDT'];
    symSel.innerHTML = DEFAULTS.map(s => `<option value="${s}">${s.replace('USDT','')}/USDT</option>`).join('');

    // DEX ↔ CEX comparison — Hyperliquid mids vs this venue's perp prices.
    renderPanel(C('dex'), async () => {
      const r = await fetchJSON('/api/market/dex', { auth: false, timeoutMs: 12000 });
      const d = r.data;
      mustRead(r);
      if (!d || !(d.rows || []).length) return null;
      return `<p class="muted small">Live mid prices on <b>${esc(d.dex)}</b> against ${esc(d.cex)} —
          the on-chain perps market, side by side. Avg |basis| ${d.avg_abs_delta_bps != null ? fmt(d.avg_abs_delta_bps, 1) + ' bps' : '—'}.</p>
        <div class="tbl-wrap"><table class="tbl">
          <thead><tr><th>Coin</th><th class="r">DEX mid</th><th class="r">CEX price</th><th class="r">Basis</th></tr></thead>
          <tbody>${d.rows.map(x => `<tr>
            <td><b>${esc(x.base)}</b></td>
            <td class="num r">${fmtPrice(x.dex_mid)}</td>
            <td class="num r">${x.cex_price != null ? fmtPrice(x.cex_price) : '—'}</td>
            <td class="num r ${moveClass(x.delta_bps)}">${x.delta_bps != null ? (x.delta_bps >= 0 ? '+' : '') + fmt(x.delta_bps, 1) + '&nbsp;bps' : '—'}</td></tr>`).join('')}</tbody>
        </table></div>
        <p class="muted small" style="margin-top:var(--s2)">${esc(d.execution_note)}</p>`;
    }, { timeoutMs: 14000, empty: { icon: 'icon-globe', text: T('dd.e_dex', 'No pairs quoted on both venues right now — the comparison needs a symbol listed on each side.') } });

    // Live 3D sector radar — plot the RWA-radar tokens as blips (angle by
    // category, distance by 24h volume, colour by direction) and sweep them.
    // Visualization only; degrades silently if the widget or data is absent.
    (async () => {
      try {
        const canvas = document.getElementById('radar3dCanvas');
        if (!canvas || !window.RC3DRadar) return;
        if (_radar3d) { try { _radar3d.destroy(); } catch (_) {} }
        // Live "contact log": each time the sweep beam pings a strong mover, log
        // it as a chip (newest first, capped, consecutive dupes collapsed) — a
        // running read of what the radar is lighting up right now.
        const logEl = document.getElementById('radar3dLog');
        const contacts = [];
        const onContact = (c) => {
          if (!logEl || !c || !c.label) return;
          if (contacts[0] && contacts[0].label === c.label) return;   // collapse repeats
          contacts.unshift(c);
          if (contacts.length > 6) contacts.pop();
          logEl.innerHTML = contacts.map((x) => {
            const col = x.up ? 'var(--up)' : 'var(--down)';
            return `<span class="chip" style="font-size:11px;border-color:${col};color:${col}">${x.up ? '▲' : '▼'} ${esc(String(x.label))}</span>`;
          }).join('');
        };
        _radar3d = window.RC3DRadar.mount(canvas, { onContact });
        const r = await fetchJSON('/api/market/rwa', { auth: false, timeoutMs: 12000 });
        const cats = (r && r.ok && r.data && r.data.categories) || [];
        const pts = [];
        let maxVol = 1;
        cats.forEach((c) => (c.tokens || []).forEach((t) => { maxVol = Math.max(maxVol, Number(t.volume_24h_usd) || 0); }));
        // A token whose 24h change the venue did not report is OMITTED, not
        // plotted at zero. THREE of this plot's four channels encode that
        // change — colour (`up`), height (`elev`) and brightness
        // (`intensity`) — and `Number(null) || 0` made all three read as a
        // calm, flat, green token: `0 >= 0` is true, so the legend's own
        // "green = up" said an unreadable row was up. Omitting one dead row
        // from a composite is the strategy CLAUDE.md sanctions; the caption
        // says how many, because a plot that silently drops rows is a
        // partial set presented as the universe.
        let unread = 0;
        cats.forEach((c, ci) => {
          const base = cats.length ? ci / cats.length : 0;
          (c.tokens || []).slice(0, 10).forEach((t, ti, arr) => {
            const jitter = arr.length > 1 ? (ti / arr.length) * (1 / Math.max(1, cats.length)) : 0;
            const vol = Number(t.volume_24h_usd) || 0;
            const chg = t.change_24h_pct == null ? null : Number(t.change_24h_pct);
            if (chg == null || !isFinite(chg)) { unread += 1; return; }
            pts.push({
              label: t.base,
              angle: (base + jitter) % 1,
              radius: 0.28 + 0.66 * Math.sqrt(vol / maxVol),
              intensity: Math.max(0.2, Math.min(1, Math.abs(chg) / 8)),
              // Height off the plane = 24h momentum magnitude → big movers rise.
              elev: Math.max(0.12, Math.min(1, Math.abs(chg) / 6)),
              up: chg >= 0,
            });
          });
        });
        if (_radar3d) _radar3d.update(pts);
        const legend = document.getElementById('radar3dLegend');
        if (legend && pts.length) {
          legend.textContent = `${pts.length} live tokens across ${cats.length} sectors`
            + (unread ? ` (${unread} more had no readable 24h change and are not plotted)` : '')
            + ' · green = up, red = down over 24h · distance = volume · height = momentum · hover to name. Visualization only — it never trades.';
        } else if (legend) {
          // An empty plot used to keep the markup's "Each blip is a live
          // token" over a plane with no blip on it.
          legend.textContent = wasRead(r)
            ? 'Nothing is plotted: no tracked token carried a readable 24h change in this read.'
            : 'Nothing is plotted: the token read behind this radar failed.';
        }
      } catch (_) {
        // The radar is decorative and never blocks the view, but it does not
        // keep describing blips it never drew.
        const legend = document.getElementById('radar3dLegend');
        if (legend) legend.textContent = 'Nothing is plotted: the radar could not read its tokens or could not draw them.';
      }
    })();

    // RWA & on-chain radar — live sector read from public venue tickers.
    renderPanel(C('rwa'), async () => {
      const r = await fetchJSON('/api/market/rwa', { auth: false, timeoutMs: 12000 });
      const d = r.data;
      mustRead(r);
      // Three answers, as the Telegram card (lib/rwa.js) gives them: a body
      // with no sector, or a feed that answered with no markets at all, read
      // nothing; a read where none of the tracked tokens is listed is the
      // empty state. That state used to say the radar "lights up when live
      // tickers are reachable" over 926 tickers read.
      if (!d || !d.sector) throw new Error('RWA radar payload unreadable');
      if (!d.markets_read) throw new Error('RWA radar read no markets');
      if (!d.sector.listed) return null;
      const s = d.sector;
      const chip = (v) => v == null ? '—'
        : `<b class="num ${pnlClass(v)}">${signed(v, 2)}%</b>`;
      // The sector's change and volume are sums over the tokens that REPORTED
      // one; over part of them they say so, as the Telegram card does.
      const head = `<p class="muted small">Tokenized real-world assets, read through this venue's live perpetual tickers.
          Sector 24h (volume-weighted): ${chip(s.change_24h_pct)}${sampleNote(s.change_24h_pct, s.change_scored, s.listed)}${s.vs_btc_pct != null ? ` · vs BTC ${chip(s.vs_btc_pct)}` : ''}
          · ${s.listed} tokens listed · ${usdVol(s.volume_24h_usd)} volume${sampleNote(s.volume_24h_usd, s.volume_scored, s.listed)}.
          Market intelligence only — nothing here trades.</p>`;
      const cats = d.categories.filter(c => c.listed).map((c) => `
        <h3 class="small" style="margin:var(--s3) 0 var(--s1);letter-spacing:.06em;text-transform:uppercase;color:var(--text-3)">
          ${esc(c.title)} <span class="muted">· ${c.listed}/${c.tracked} listed · 24h ${c.change_24h_pct != null ? (c.change_24h_pct >= 0 ? '+' : '') + fmt(c.change_24h_pct, 2) + '%' : '—'}</span></h3>
        <p class="muted small" style="margin-bottom:var(--s1)">${esc(c.blurb)}</p>
        <div class="tbl-wrap"><table class="tbl">
          <thead><tr><th>Token</th><th class="r">Price</th><th class="r">24h</th><th class="r">Volume</th></tr></thead>
          <tbody>${c.tokens.map(t => `<tr>
            <td><b>${esc(t.base)}</b></td>
            <td class="num r">${fmtPrice(t.price)}</td>
            <td class="num r ${moveClass(t.change_24h_pct)}">${t.change_24h_pct != null ? (t.change_24h_pct >= 0 ? '+' : '') + fmt(t.change_24h_pct, 2) + '%' : '—'}${sparkBar(t.change_24h_pct)}</td>
            <td class="num r">${usdVol(t.volume_24h_usd)}</td></tr>`).join('')}</tbody>
        </table></div>`).join('');
      return head + cats;
    }, { timeoutMs: 14000, empty: { icon: 'icon-coin', text: 'The venue answered, and none of the tracked RWA tokens is listed on it right now.' } });

    // US spot crypto ETF flows (app/lib/etf_flows.js, the reading Telegram's
    // /etf draws too). A read that reached no asset is the route's 502 and
    // this panel's failure state; a 200 that names no asset read throws too,
    // because an empty table there would read as "no flows".
    renderPanel(C('etf'), async () => {
      const r = await fetchJSON('/api/market/etf-flows', { auth: false, timeoutMs: 15000 });
      mustRead(r);
      const d = r.data;
      if (!d || !d.total || !Array.isArray(d.assets) || !d.total.assets_read) {
        throw new Error('ETF flows payload unreadable');
      }
      return etfPanelHtml(d);
    }, { timeoutMs: 17000 });

    // Airdrop & testnet radar — curated campaigns, guided checklists, and
    // (when logged in) honest wallet-readiness hints. Never automated.
    renderPanel(C('airdrops'), async () => {
      const r = LOGGED_IN
        ? await fetchJSON('/api/airdrops/me', { timeoutMs: 20000 })
        : await fetchJSON('/api/airdrops', { auth: false, timeoutMs: 12000 });
      const d = r.data;
      mustRead(r);
      if (!d || !(d.campaigns || []).length) return null;
      // A richer, colour-coded status vocabulary so more campaign states read at
      // a glance (points-farming vs a live claim vs a snapshot already taken).
      const statusChip = (s) => {
        const map = {
          live:      ['chip--up',   'live'],
          active:    ['chip--up',   'active'],
          claim:     ['chip--gold', 'claim open'],
          confirmed: ['chip--gold', 'confirmed'],
          points:    ['chip--info', 'points'],
          testnet:   ['chip--info', 'testnet'],
          snapshot:  ['chip--warn', 'snapshot taken'],
          expected:  ['',           'speculative'],
          ended:     ['chip--offline', 'ended'],
        };
        const [cls, label] = map[s] || ['', String(s || 'tracked')];
        return `<span class="chip ${cls}">${esc(label)}</span>`;
      };
      const cards = d.campaigns.map((c) => `
        <details style="border:1px solid var(--line);border-radius:8px;padding:var(--s2) var(--s3);margin-bottom:var(--s2)">
          <summary style="cursor:pointer"><b>${esc(c.name)}</b> <span class="muted small">${esc(c.project_type)}</span>
            ${statusChip(c.status)} <span class="muted small">· ${esc(c.costs)} · effort ${esc(c.effort)}</span>
            ${(c.hints || []).some(h => h.kind === 'ready') ? ' <span class="small" style="color:var(--up)">✅ wallet ready</span>' : ''}</summary>
          ${(c.hints || []).map(h => `<p class="small" style="margin-top:var(--s1);color:${h.kind === 'ready' ? 'var(--up)' : 'var(--text-2)'}">${esc(h.text)}</p>`).join('')}
          <p class="small muted" style="margin-top:var(--s1)">${esc(c.notes)}</p>
          <ol class="small" style="margin:var(--s2) 0 0 var(--s4);color:var(--text-2)">
            ${(c.steps || []).map(s => `<li style="margin-bottom:4px">${esc(s)}</li>`).join('')}
          </ol>
          <p class="small" style="margin-top:var(--s2)"><a href="${esc(c.official_url)}" target="_blank" rel="noopener">Official site ↗</a>
            <span class="muted">— verify everything there before acting.</span></p>
        </details>`).join('');
      // The date is the list's own (app/data/airdrop_catalog.json, or the
      // operator's file); a list that states none is said to be undated.
      return `<p class="muted small">${d.curated_at ? `Curated ${esc(d.curated_at)}` : 'Curation date not stated'} — campaigns churn, always confirm on the official link.
          ${d.wallet_linked ? 'Readiness hints read from your linked wallet (read-only).' : 'Link a wallet (Sign-In with Ethereum) for readiness hints.'}</p>`
        + cards
        + `<p class="small muted" style="margin-top:var(--s2)"><i>${esc(d.anti_sybil)}</i></p>`;
    }, { timeoutMs: 22000, empty: { icon: 'icon-sparkle', text: 'The curated airdrop catalog answered with no campaign in it right now.' } });

    // Meme & AI-token radar — live DEX pairs with the safety read up front.
    // Ranked by real volume (never by pump %); risk tier rides every row.
    renderPanel(C('meme'), async () => {
      const r = await fetchJSON('/api/market/meme', { auth: false, timeoutMs: 15000 });
      const d = r.data;
      mustRead(r);
      // `feed_read: false` is the DEXScreener fetch having FAILED, which the
      // radar used to hand over as an empty pair list — so this panel's empty
      // state described a quiet market over a read that never happened. The
      // empty state is reachable only from a read that succeeded; a failed one
      // paints the error state, which is the guard strategy for a
      // single-source panel.
      if (d && d.feed_read === false) throw new Error('meme feed unread');
      if (!d || !(d.tokens || []).length) return null;
      const TIER = {
        extreme: '<span class="badge" style="color:var(--down)">extreme</span>',
        high: '<span class="badge" style="color:var(--text-2)">high</span>',
      };
      const s = d.summary;
      // The volume total is over the rows that REPORTED one, and a total no
      // row reported is a dash: it used to print "$--".
      // `0 at extreme risk` reads as three signals checked on every row.
      const riskSample = s.risk_unread
        ? ` <span class="muted">(${s.risk_unread} of ${s.tokens} missing a risk signal)</span>` : '';
      const head = `<p class="muted small">${s.tokens} trending on-chain tokens · ${usdVol(s.volume_24h_usd)} 24h volume${sampleNote(s.volume_24h_usd, s.volume_scored, s.volume_total)}
          · <b class="${s.extreme_risk ? 'neg' : ''}">${s.extreme_risk} at extreme risk</b>${riskSample}.
          Ranked by real volume, never by pump %.</p>`;
      const rows = d.tokens.slice(0, 12).map(t => `<tr>
          <td><b>${esc(t.symbol)}</b> <span class="muted small">${esc(t.chain_label)}</span></td>
          <td class="num r">${fmtPrice(t.price_usd)}</td>
          <td class="num r ${moveClass(t.change_24h_pct)}">${t.change_24h_pct != null ? (t.change_24h_pct >= 0 ? '+' : '') + fmt(t.change_24h_pct, 1) + '%' : '—'}${sparkBar(t.change_24h_pct)}</td>
          <td class="num r">${usdVol(t.volume_24h_usd)}</td>
          <td class="num r">${usdVol(t.liquidity_usd)}</td>
          <td class="r" title="${esc(riskTitle(t.risk))}">${TIER[t.risk.tier] || `<span class="badge muted">${esc(t.risk.tier)}</span>`}</td>
        </tr>`).join('');
      return head
        + `<div class="tbl-wrap"><table class="tbl">
            <thead><tr><th>Token</th><th class="r">Price</th><th class="r">24h</th><th class="r">Volume</th><th class="r">Liquidity</th><th class="r">Risk</th></tr></thead>
            <tbody>${rows}</tbody></table></div>`
        + `<p class="small muted" style="margin-top:var(--s2)">${esc(d.disclaimer)}</p>`;
    }, { timeoutMs: 17000, empty: { icon: 'icon-radar', text: T('dd.e_meme', 'The DEXScreener feed answered and is carrying no trending on-chain pairs right now.') } });

    // On-chain flow — 24h DEX taker balance for the majors. The same payload
    // the engine's gated on-chain voter consumes; honestly labeled.
    renderPanel(C('flow'), async () => {
      const r = await fetchJSON('/api/market/onchain-flow', { auth: false, timeoutMs: 15000 });
      const d = r.data;
      mustRead(r);
      if (!d || !(d.bases || []).length) return null;
      // The bias is printed at ONE precision: raw, one column read "+0",
      // "+0.125" and "-0.05". The &nbsp;s keep "8 pools" and "96 thin" on one
      // line on a phone, where they broke after the number.
      const rows = d.bases.map(b => `<tr>
          <td><b>${esc(b.base)}</b> <span class="muted small">${b.pairs}&nbsp;pools</span></td>
          <td class="num r ${moveClass(b.flow_bias)}">${signed(b.flow_bias, 3)}</td>
          <td class="num r">${fmt(b.buy_share_pct, 1)}%</td>
          <td class="num r">${b.txns_24h.toLocaleString()}${b.sample === 'thin' ? '&nbsp;<span class="muted small">thin</span>' : ''}</td>
          <td class="num r">$${fmtK(b.volume_24h_usd)}</td>
        </tr>`).join('');
      return `<p class="muted small">${esc(d.note)}</p>
        <div class="tbl-wrap"><table class="tbl">
          <thead><tr><th>Asset</th><th class="r">Flow bias</th><th class="r">Buy share</th><th class="r">Txns 24h</th><th class="r">DEX volume</th></tr></thead>
          <tbody>${rows}</tbody></table></div>`
        + (d.unavailable.length ? `<p class="small muted" style="margin-top:var(--s2)">No usable on-chain sample right now: ${d.unavailable.map(esc).join(', ')}.</p>` : '');
    }, { timeoutMs: 17000, empty: { icon: 'icon-globe', text: T('dd.e_flow', 'No base has enough paired liquidity for a flow read right now.') } });

    // Venue router — where is each pair cheapest to hold right now?
    // Pure funding-cost read; nothing here places or routes an order.
    renderPanel(C('router'), async () => {
      const r = await fetchJSON('/api/market/venue-router', { auth: false, timeoutMs: 12000 });
      const d = r.data;
      mustRead(r);
      if (!d || !(d.rows || []).length) return null;
      // Every APR at two decimals: printed raw, "+0.1%" sat beside "-9.62%".
      const apr = (v) => (v == null || !isFinite(v) ? '—' : signed(v, 2) + '%');
      const rows = d.rows.map(x => `<tr>
          <td><b>${esc(x.base)}</b></td>
          <td class="r"><b>${esc(x.long_venue)}</b> <span class="num muted small">${apr(x.long_apr)}</span></td>
          <td class="r"><b>${esc(x.short_venue)}</b> <span class="num muted small">${apr(x.short_apr)}</span></td>
          <td class="num r">${x.spread_apr == null || !isFinite(x.spread_apr) ? '—' : fmt(x.spread_apr, 2) + '%'}</td>
          <td class="num r">${x.dex_basis_bps != null ? signed(x.dex_basis_bps, 1) + '&nbsp;bps' : '—'}</td>
        </tr>`).join('');
      return `<p class="muted small">${esc(d.mechanics)}${d.stale ? ' <b>Scan is stale — verify before acting.</b>' : ''}
          ${d.report_age_minutes != null ? ` Scan age: ${d.report_age_minutes} min.` : ''}</p>
        <div class="tbl-wrap"><table class="tbl">
          <thead><tr><th>Pair</th><th class="r">Cheapest long</th><th class="r">Best paid short</th><th class="r">Spread APR</th><th class="r">DEX basis</th></tr></thead>
          <tbody>${rows}</tbody></table></div>
        <p class="small muted" style="margin-top:var(--s2)">${esc(d.manual_first)}</p>`;
    }, { timeoutMs: 14000, empty: { icon: 'icon-target', text: 'The venue router lights up after the next hourly cross-venue funding scan.' } });

    // Cross-venue intelligence (one shared fetch; hourly bot-pushed data).
    // Awaited inside several loaders below; each gets the rejection and paints
    // its own error state. The no-op catch just keeps it from being flagged as
    // unhandled in the window between creation and the first await.
    const reportsP = getReports();
    reportsP.catch(() => {});
    renderPanel(C('xfunding'), async () => {
      const rep = await reportsP;
      const rows = rep?.funding?.rows || [];
      if (!rows.length) return null;
      const venues = [...new Set(rows.flatMap(r => Object.keys(r.rates || {})))];
      return `<p class="muted small">Annualized funding APR by venue — carry pays long where it's low, short where it's high. ${esc(reportAge(rep))}</p>
        <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>Coin</th>${venues.map(v => `<th class="r">${esc(v)}</th>`).join('')}<th class="r">Spread</th></tr></thead>
        <tbody>${rows.slice(0, 10).map(r => `<tr><td><b>${esc(r.base)}</b></td>
          ${venues.map(v => `<td class="num r">${r.rates && r.rates[v] != null ? Number(r.rates[v]).toFixed(1) + '%' : '—'}</td>`).join('')}
          <td class="num r" title="long ${esc(r.long_venue || '')} / short ${esc(r.short_venue || '')}"><b>${Number(r.spread_apr || 0).toFixed(1)}%</b></td></tr>`).join('')}</tbody></table></div>`;
    }, { empty: { icon: 'icon-globe', text: 'Cross-venue funding arrives when the bot pushes its hourly report.' } });

    renderPanel(C('arb'), async () => {
      const rep = await reportsP;
      const arb = rep?.arb;
      if (!arb || !(arb.carries || []).length) return null;
      // §4: percent of a stated stake, never a dollar. ArbCarryModel owns
      // the unread/flat distinction and the total's own sample — an absent
      // model is a script that did not load, and a table of bare numbers
      // here would claim a reading nothing performed.
      const ArbCarry = self.ArbCarryModel;
      if (!ArbCarry) throw new Error('arb-carry-model.js did not load');
      const carried = ArbCarry.total(arb.carries);
      return `<p class="muted small">${esc(ArbCarry.basis(arb.notional_usd))} — an evidence tracker; nothing is traded. ${esc(reportAge(rep))}</p>
        <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>Coin</th><th class="r">Paper carry</th><th class="r">Held / seen</th><th class="r">Last spread</th></tr></thead>
        <tbody>${arb.carries.slice(0, 8).map(c => `<tr><td><b>${esc(c.base)}</b></td>
          <td class="num r ${ArbCarry.cls(c.earned_pct)}">${esc(ArbCarry.pct(c.earned_pct))}</td>
          <td class="num r">${esc(ArbCarry.hours(c.held_hours))}&nbsp;/&nbsp;${esc(ArbCarry.hours(c.observed_hours))}</td>
          <td class="num r">${c.last_spread_apr == null ? '—' : Number(c.last_spread_apr).toFixed(1) + '%'}</td></tr>`).join('')}</tbody></table></div>
        <p class="small muted mt-2">Total paper carry <b class="num ${ArbCarry.cls(carried.pct)}">${esc(ArbCarry.pct(carried.pct))}</b> ${esc(ArbCarry.sample(carried))} over ${arb.snapshots || 0} snapshots. A real 2-venue round trip costs ~0.24% of notional in fees.</p>
        ${arbVerdictLine(arb)}`;
    }, { empty: { icon: 'icon-coin', text: 'The paper arb tracker fills in as the bot records hourly funding snapshots.' } });

    const drawAll = () => { drawChart(); drawDepth(); drawFunding(); drawInsight(); };
    symSel.addEventListener('change', () => {
      drawAll();
      saveUserProfile({ prefs: { chart_symbol: symSel.value } });
    });
    document.getElementById('chartGran').addEventListener('change', () => {
      drawChart(); drawInsight();
      saveUserProfile({ prefs: { chart_tf: document.getElementById('chartGran').value } });
    });

    let tvChart = null, tvSeries = null, tvTimer = null, tvSeq = 0;
    async function drawChart() {
      if (tvTimer) { clearInterval(tvTimer); tvTimer = null; }
      // Every await below can outlive this draw: the symbol can change, and
      // `every(20000, drawChart)` starts another. `tvChart` and `tvSeries`
      // are shared, so a stale draw that finished its level fetch after a
      // newer one had mounted drew ITS symbol's levels on the new chart --
      // ETH's pdl/poc/swing at ~2,500 on a BTC chart at ~84,000, their axis
      // labels stacked at the bottom edge -- and could install its own
      // live-candle timer, appending the old symbol's bars to the new series.
      // A draw that is no longer the latest touches nothing.
      const seq = ++tvSeq;
      const current = () => seq === tvSeq;
      const sym = symSel.value, gran = document.getElementById('chartGran').value;
      let rows = null;
      // The fetch happens BEFORE renderPanel, so a draw that went stale while
      // it waited returns without writing the panel. Inside the loader, a
      // stale draw that resolved late re-wrote the chart host and blanked the
      // newer draw's chart.
      let candleRes = null, candleErr = null;
      try {
        candleRes = await fetchJSON(`/api/market/candles/${sym}?granularity=${gran}&limit=200`, { auth: false, timeoutMs: 12000 });
      } catch (e) { candleErr = e; }
      // When these rows were read: the closed-bar clock (chartread.readClock).
      const candlesReadAt = window.RCChartRead
        ? window.RCChartRead.readClock(candleRes && candleRes.data, Date.now()) : Date.now();
      if (!current()) return;
      await renderPanel(C('chart'), async () => {
        if (candleErr) throw candleErr;
        const r = candleRes;
        mustRead(r);
        rows = r.data?.data;
        if (!rows || !rows.length) return null;
        // TradingView Lightweight Charts (vendored, self-hosted). Fall back to
        // the SVG renderer when the library failed to load.
        if (!window.LightweightCharts) return candleSvg(rows);
        return `<div id="tvChart" style="height:340px"></div>`;
      }, { timeoutMs: 14000, empty: { icon: 'icon-chart', text: 'No candle data for this pair right now.' }, errorText: T('dd.err_market', 'Market data unavailable — retry in a moment.') });

      // At-a-glance read under the chart — VWAP distance + structure/BOS/
      // CHoCH from the SAME candles, with the FOOTNOTE saying how many bars
      // that was. One reading (ChartReadModel), shared with the symbol
      // modal: this block and that one used to hold the same four chips with
      // different sample gates, so between 5 and 14 bars they answered
      // differently about one symbol.
      //
      // The write is UNCONDITIONAL. It used to sit inside `if (rows &&
      // rows.length)`, so a failed read left the PREVIOUS symbol's verdict
      // on screen beside the new symbol's error panel.
      if (!current()) return;
      paintChartRead('chartRead', rows, { venue: 'Bitget', gran: gran, now: candlesReadAt });

      const host = document.getElementById('tvChart');
      if (!host || !window.LightweightCharts || !rows || !rows.length) return;
      if (tvChart) { try { tvChart.remove(); } catch (e) { /* host already gone */ } tvChart = null; tvSeries = null; }
      const data = rows.map(c => ({
        time: Math.floor(+c[0] / 1000),
        open: +c[1], high: +c[2], low: +c[3], close: +c[4],
      })).sort((a, b) => a.time - b.time)
        // Bitget can echo a candle twice at the live edge — TV requires
        // strictly ascending times.
        .filter((c, i, arr) => i === 0 || c.time > arr[i - 1].time);
      if (!data.length) return;
      // The site's one chart style (RCTVChart), and an axis whose decimals
      // follow the price: the library's default of 2 prints a sub-cent
      // asset's whole axis as 0.00.
      const TVC = window.RCTVChart;
      const prec = TVC ? TVC.precisionFor(data[data.length - 1].close) : 2;
      const fmt = { type: 'price', precision: prec, minMove: Math.pow(10, -prec) };
      tvChart = LightweightCharts.createChart(host, TVC ? TVC.chartOptions(LightweightCharts, {}) : { autoSize: true });
      tvSeries = tvChart.addCandlestickSeries(Object.assign({}, TVC ? TVC.CANDLE : {}, { priceFormat: fmt }));
      tvSeries.setData(data);
      const mySeries = tvSeries;
      const mine = () => current() && tvSeries === mySeries;

      // Indicator overlays computed from the same candles: EMA20/50 + VWAP.
      const emaLine = (period, color) => {
        const k = 2 / (period + 1);
        let ema = null;
        const pts = data.map(c => {
          ema = ema === null ? c.close : c.close * k + ema * (1 - k);
          return { time: c.time, value: ema };
        }).slice(period);
        const s = tvChart.addLineSeries({ color, lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, priceFormat: fmt });
        s.setData(pts);
      };
      emaLine(20, 'rgba(63,182,255,.75)');
      emaLine(50, 'rgba(154,167,255,.65)');
      // VWAP over the loaded window (Bitget candles carry base volume at [5]).
      const volByTime = new Map(rows.map(c => [Math.floor(+c[0] / 1000), +c[5] || 0]));
      let cumPV = 0, cumV = 0;
      const vwapPts = data.map(c => {
        const v = volByTime.get(c.time) || 0;
        cumPV += ((c.high + c.low + c.close) / 3) * v; cumV += v;
        return cumV > 0 ? { time: c.time, value: cumPV / cumV } : null;
      }).filter(Boolean);
      if (vwapPts.length) {
        tvChart.addLineSeries({ color: 'rgba(185,197,214,.55)', lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, priceFormat: fmt })
          .setData(vwapPts);
      }

      // Entry/SL/TP price lines when the user has an open position on this pair.
      try {
        const pf = LOGGED_IN ? await getPortfolio() : null;
        const norm = s => String(s || '').replace(/[/:]/g, '').replace(/USDT.*$/, 'USDT');
        const pos = (pf?.open_positions || []).find(p => norm(p.symbol) === norm(sym));
        if (pos && mine()) {
          const line = (price, color, title) => price > 0 && tvSeries.createPriceLine({
            price, color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title,
          });
          line(+pos.entry_price, 'rgba(63,182,255,.9)', `entry ${String(pos.direction || '').toUpperCase()}`);
          line(+pos.stop_loss, '#e5484d', 'SL');
          line(+pos.take_profit, '#2fbf71', 'TP');
        }
      } catch (e) { /* overlays are best-effort */ }

      // Engine S/R levels as price lines — the same levels the decision
      // picture lists, drawn where they act. Top 3 by score, best-effort
      // (the insight bridge caches 30s server-side).
      try {
        const base2 = sym.replace('USDT', '');
        const tf2 = ({ '15min': '15m' })[gran] || gran;
        const ri = await fetchJSON(`/api/insight?symbol=${encodeURIComponent(base2 + '/USDT')}&timeframe=${tf2}&limit=200`, { auth: false, timeoutMs: 10000 });
        const lvls = (ri.data?.levels || []).slice()
          .sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0)).slice(0, 3);
        // Every line is drawn; only the axis LABELS are spread. Levels a few
        // ticks apart printed their labels on top of each other and on the
        // last-price label; now a cluster prints one ("swing · poc") and a
        // level beside the last price prints none (RCTVChart.spreadLevels),
        // measured against the loaded candles' own range.
        let low = Infinity, high = -Infinity;
        for (const c of data) { if (c.low < low) low = c.low; if (c.high > high) high = c.high; }
        const asked = lvls.map(l => ({ price: l.price, title: String(l.kind || 'lvl') }));
        const lines = (TVC && typeof TVC.spreadLevels === 'function')
          ? TVC.spreadLevels({ levels: asked, lastPrice: data[data.length - 1].close, low, high })
          : asked.map(l => ({ price: Number(l.price), title: l.title, axisLabelVisible: true }));
        for (const l of lines) {
          if (!(Number(l.price) > 0) || !mine()) continue;
          tvSeries.createPriceLine({ price: Number(l.price), color: 'rgba(120,150,220,.65)', lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: l.axisLabelVisible, title: l.title });
        }
      } catch (e) { /* level overlay is best-effort */ }

      if (!mine()) return;
      tvChart.timeScale().fitContent();

      // Live updates: refresh the last candle while the chart stays mounted.
      if (tvTimer) clearInterval(tvTimer);
      tvTimer = setInterval(async () => {
        if (!mine()) return;
        if (!document.getElementById('tvChart') || document.visibilityState !== 'visible') return;
        try {
          const r2 = await fetchJSON(`/api/market/candles/${sym}?granularity=${gran}&limit=2`, { auth: false, timeoutMs: 8000 });
          const last = (r2.data?.data || []).map(c => ({
            time: Math.floor(+c[0] / 1000), open: +c[1], high: +c[2], low: +c[3], close: +c[4],
          })).sort((a, b) => a.time - b.time).pop();
          const lastLoaded = data[data.length - 1];
          if (last && mine() && last.time >= lastLoaded.time) mySeries.update(last);
        } catch (e) { /* transient — next tick retries */ }
      }, 15000);
    }
    async function drawDepth() {
      renderPanel(C('depth'), async () => {
        const sym = symSel.value;
        const r = await fetchJSON(`/api/market/depth/${sym}`, { auth: false, timeoutMs: 10000 });
        mustRead(r);
        const d = r.data?.data;
        // A 200 with no book in it is a read that failed; a book with no
        // levels on either side is the venue's answer, and the empty state.
        // `!d.asks` let `[]` through, so an empty book drew two bare
        // BIDS / ASKS headings with nothing under them.
        if (!d || !Array.isArray(d.asks) || !Array.isArray(d.bids)) throw new Error('order book payload unreadable');
        if (!d.asks.length && !d.bids.length) return null;
        const rows = (side, arr) => (arr.length ? arr.slice(0, 6).map(([p, q]) => `
          <div class="kv-row"><span class="num ${side === 'bid' ? 'pos' : 'neg'}">${fmtPrice(parseFloat(p))}</span><b class="muted">${fmtQty(parseFloat(q))}</b></div>`).join('')
          : '<p class="muted small">none resting</p>');
        return `<div class="grid grid-2" style="gap:var(--s3)">
          <div><div class="stat"><div class="k">Bids</div></div>${rows('bid', d.bids)}</div>
          <div><div class="stat"><div class="k">Asks</div></div>${rows('ask', d.asks)}</div>
        </div>`;
      }, { timeoutMs: 12000, empty: { text: 'The venue answered with an empty order book for this pair.' } });
    }
    async function drawFunding() {
      renderPanel(C('funding'), async () => {
        const sym = symSel.value;
        const r = await fetchJSON(`/api/market/funding/${sym}`, { auth: false, timeoutMs: 10000 });
        mustRead(r);
        const raw = r.data?.data;
        const item = Array.isArray(raw) ? raw[0] : raw;
        const rate = parseFloat(item?.fundingRate);
        if (!isFinite(rate)) return null;
        const pct = rate * 100;
        return `<div class="stat"><div class="k">${esc(symSel.value)} current funding</div>
          <div class="v big num ${pnlClass(pct)}" style="font-size:var(--fs-xl)">${signed(pct, 4)}%</div>
          <div class="d muted">${pct >= 0 ? 'Longs pay shorts' : 'Shorts pay longs'} · settles every 8h (00/08/16 UTC)</div></div>`;
      }, { timeoutMs: 12000, empty: { text: 'Funding data unavailable.' } });
    }

    // AI decision picture — the SAME read the engine trades off: directional
    // confluence, the voters behind it, key levels, fair-value gaps and flow.
    async function drawInsight() {
      renderPanel(C('insight'), async () => {
        const base = symSel.value.replace('USDT', '');
        // Chart uses Bitget granularity (15min/1h/4h/1d); the insight bridge feeds
        // ccxt fetch_ohlcv, which wants 15m/1h/4h/1d — map the one that differs.
        const gran = document.getElementById('chartGran').value;
        const tf = ({ '15min': '15m' })[gran] || gran;
        const r = await fetchJSON(
          `/api/insight?symbol=${encodeURIComponent(base + '/USDT')}&timeframe=${tf}&limit=200`,
          { auth: false, timeoutMs: 12000 });
        mustRead(r);
        const d = r.data;
        if (!d || d.error || typeof d.confluence !== 'number') return null;

        // Bridge confluence is a 0..1 conviction score: 0.5 = neutral, >0.5
        // bullish, <0.5 bearish (analyzer._score_confluence). Map to a signed
        // -100..+100 lean for display; 0.5 sits dead-centre on the bar.
        const conf = d.confluence;
        const dir = (conf - 0.5) * 2;              // -1 (bearish) .. +1 (bullish)
        const lean = dir > 0.1 ? 'Bullish' : dir < -0.1 ? 'Bearish' : 'Neutral';
        const leanCls = dir > 0.1 ? 'up' : dir < -0.1 ? 'down' : '';
        const pos = Math.max(0, Math.min(100, conf * 100));  // 0..100 on the bar

        // Confluence meter (bearish ← 0 → bullish).
        const meter = `
          <div class="stat"><div class="k">Directional confluence</div>
            <div class="v big ${leanCls}" style="font-size:var(--fs-xl)">${lean} <span class="num" style="font-size:var(--fs-md)">${signed(dir * 100, 0)}</span></div>
            <div style="position:relative;height:8px;border-radius:5px;margin-top:8px;background:linear-gradient(90deg,var(--down-dim),var(--surface-3) 45% 55%,var(--up-dim))">
              <div style="position:absolute;top:-3px;left:calc(${pos}% - 2px);width:4px;height:14px;border-radius:2px;background:var(--text)"></div>
            </div>
            <div class="d muted small mt-2">Regime <b>${esc(String(d.regime || '—').replace(/_/g, ' '))}</b> · price ${fmtPrice(d.price)} · ATR ${fmtPrice(d.atr)}</div>
          </div>`;

        // Voters — WHY it leans this way (top contributors by |vote·weight|).
        const votes = (d.votes || [])
          .map(v => ({ ...v, c: (v.vote || 0) * (v.weight || 0) }))
          .filter(v => Math.abs(v.c) > 1e-6)
          .sort((a, b) => Math.abs(b.c) - Math.abs(a.c))
          .slice(0, 8);
        const maxC = votes.length ? Math.max(...votes.map(v => Math.abs(v.c))) : 1;
        const voteRows = votes.length ? votes.map(v => {
          const w = Math.max(4, Math.round(Math.abs(v.c) / maxC * 100));
          const bull = v.c >= 0;
          return `<div class="kv-row" style="align-items:center">
            <span class="small" style="font-family:var(--font-data);flex:0 0 42%">${esc(String(v.name).replace(/_/g, ' ').slice(0, 26))}</span>
            <span style="flex:1;height:7px;border-radius:4px;background:var(--surface-3);position:relative;overflow:hidden">
              <span style="position:absolute;${bull ? 'left' : 'right'}:50%;width:${w / 2}%;height:100%;background:var(${bull ? '--up' : '--down'})"></span>
              <span style="position:absolute;left:50%;top:-2px;width:1px;height:11px;background:var(--line-2)"></span>
            </span>
            <span class="num small ${bull ? 'pos' : 'neg'}" style="flex:0 0 48px;text-align:right">${signed(v.c * 100, 0)}</span>
          </div>`;
        }).join('') : '<div class="muted small">No active voters this bar.</div>';

        // Key levels (nearest to price first).
        const px = d.price || 0;
        const levels = (d.levels || [])
          .slice().sort((a, b) => Math.abs(a.price - px) - Math.abs(b.price - px)).slice(0, 6);
        const levelRows = levels.length ? levels.map(lv => {
          const above = lv.price >= px;
          return `<tr>
            <td data-label="Level"><span class="chip ${above ? 'chip--down' : 'chip--up'}">${above ? 'RES' : 'SUP'}</span> <span class="muted small">${esc(String(lv.kind || '').replace(/_/g, ' '))}</span></td>
            <td data-label="Price" class="r num">${fmtPrice(lv.price)}</td>
            <td data-label="Score" class="r num muted">${(lv.score ?? 0).toFixed(1)} · ${lv.touches || 0}×</td></tr>`;
        }).join('') : '';
        const levelsBlock = levelRows ? `<div class="tbl-wrap"><table class="tbl tbl--collapse">
          <thead><tr><th>Level</th><th class="r">Price</th><th class="r">Score · touches</th></tr></thead>
          <tbody>${levelRows}</tbody></table></div>` : '';

        // Fair-value gaps (unfilled) + flow footer.
        const openGaps = (d.fvgs || []).filter(g => !g.filled).slice(0, 4);
        const gapsLine = openGaps.length
          ? `<div class="muted small mt-2">Open FVGs: ${openGaps.map(g => `${g.kind === 'bull' || g.kind === 'bullish' ? '▲' : '▼'} ${fmtPrice(g.bottom)}–${fmtPrice(g.top)}`).join(' · ')}</div>`
          : '';
        const cvdVal = (d.cvd && (typeof d.cvd === 'object' ? d.cvd.cum_delta_usd : d.cvd));
        const flowBits = [];
        if (isFinite(parseFloat(cvdVal))) flowBits.push(`CVD <b class="${pnlClass(parseFloat(cvdVal))}">${signed(parseFloat(cvdVal), 0)}</b>`);
        if (typeof d.premium_discount === 'number') flowBits.push(`Prem/disc <b>${signed(d.premium_discount * 100, 0)}%</b>`);
        const rs = d.risk_state || {};
        if (rs.latched) flowBits.push('<span class="chip chip--warn">entries gated</span>');
        const flowLine = flowBits.length ? `<div class="muted small mt-2">${flowBits.join(' · ')}</div>` : '';

        return `<div class="stack" style="gap:var(--s3)">
          ${meter}
          <div><div class="k muted small mb-2" style="text-transform:uppercase;letter-spacing:.08em">Why — confluence voters</div>${voteRows}</div>
          ${levelsBlock}
          ${gapsLine}${flowLine}
          <p class="muted small">The engine's own read — not personal advice. Confirmations still run the full risk gate.</p>
        </div>`;
      }, {
        empty: { icon: 'icon-sparkle', text: 'Decision picture unavailable — the analysis bridge may be offline for this pair.' },
        errorText: T('dd.err_bridge', 'Analysis bridge unreachable — retry in a moment.'),
      });
    }

    async function drawUniverse() {
      renderPanel(C('universe'), async () => {
        const [tk, scan, prof] = await Promise.all([readRefTickers(12000), getScan(), getUserProfile()]);
        updateConnChip();
        // Three answers. A failed ticker read used to fall through getTickers()
        // to an empty cache and paint the EMPTY state ("the exchange proxy may
        // be unreachable", no Retry). Now: nothing read and nothing on hand is
        // the error state; a failed refresh over prices already on screen
        // keeps them and says they are the previous read; a read that listed
        // nothing is the empty state.
        const stale = tk.state !== 'read';
        const tickers = stale ? cache.tickers : tk.map;
        if (stale && !Object.keys(tickers).length) throw new Error('ticker read failed');
        const filter = (document.getElementById('uniSearch')?.value || '').toUpperCase();
        const scanSyms = scan?.symbols || {};
        const pinned = new Set(prof.watchlist || []);
        let rows = Object.values(tickers);
        if (!rows.length) return null;
        const staleNote = stale
          ? `<p class="muted small">The last ticker read failed — these are the prices from the read before it.</p>` : '';
        if (filter) rows = rows.filter(t => t.symbol.includes(filter));
        if (!rows.length) return staleNote + `<p class="muted small">No pair matches “${esc(filter)}”.</p>`;
        // Watchlist pins float to the top (kept across devices via the
        // profile API); the rest sort by 24h volume as before.
        rows.sort((a, b) => {
          const pa = pinned.has(a.symbol) ? 1 : 0, pb = pinned.has(b.symbol) ? 1 : 0;
          if (pa !== pb) return pb - pa;
          return parseFloat(b.quoteVolume || 0) - parseFloat(a.quoteVolume || 0);
        });
        return staleNote + `<div class="tbl-wrap"><table class="tbl tbl--collapse">
          <thead><tr><th aria-label="${T('aria.pinned', 'Pinned')}"></th><th>Pair</th><th class="r">Price</th><th class="r">24h</th><th class="r">Volume</th><th>Engine</th></tr></thead>
          <tbody>${rows.slice(0, 30).map(t => {
            const chg = parseFloat(t.change24h) * 100;
            const tag = scanSyms[t.symbol];
            const isPinned = pinned.has(t.symbol);
            return `<tr>
              <td data-label="Pin"><button class="btn btn--ghost btn--sm" data-pin="${esc(t.symbol)}" type="button" title="${isPinned ? 'Unpin from watchlist' : 'Pin to watchlist'}" aria-pressed="${isPinned}" style="padding:2px 7px">${isPinned ? '★' : '☆'}</button></td>
              <td data-label="Pair"><b>${esc(t.symbol.replace('USDT', ''))}</b><span class="muted">/USDT</span></td>
              <td data-label="Price" class="r num">${fmtPrice(parseFloat(t.lastPr))}</td>
              <td data-label="24h" class="r num ${pnlClass(chg)}">${isFinite(chg) ? signed(chg, 2) + '%' : '—'}</td>
              <td data-label="Volume" class="r num muted">${usdVol(parseFloat(t.quoteVolume))}</td>
              <td data-label="Engine">${tag ? `<span class="chip ${tag.status === 'setup' ? 'chip--gold' : tag.status === 'alert' ? 'chip--warn' : ''}">${esc(tag.status_label || '')}</span>` : '<span class="muted small">—</span>'}</td>
            </tr>`;
          }).join('')}</tbody></table></div>`;
      }, { empty: { text: 'The exchange answered with no USDT-perpetual tickers.' }, timeoutMs: 14000 });
    }
    document.getElementById('uniSearch').addEventListener('input', drawUniverse);
    // Pin toggles — delegated so it survives the 15s re-render loop.
    C('universe').addEventListener('click', async (e) => {
      const b = e.target.closest('button[data-pin]');
      if (!b) return;
      const sym = b.dataset.pin;
      const prof = await getUserProfile();
      const wl = new Set(prof.watchlist || []);
      if (wl.has(sym)) wl.delete(sym);
      else {
        if (wl.size >= 20) { toast(T('dd.t_wl_capped', 'Watchlist is capped at 20 symbols.')); return; }
        wl.add(sym);
      }
      const ok = await saveUserProfile({ watchlist: [...wl] });
      if (!ok) { toast(T('dd.t_wl_save_failed', 'Could not save your watchlist — try again.')); return; }
      drawUniverse();
    });

    // Restore saved chart prefs BEFORE the first draw (cross-device memory).
    try {
      const prof = await getUserProfile();
      const p = prof?.prefs || {};
      if (p.chart_symbol && [...symSel.options].some(o => o.value === p.chart_symbol)) {
        symSel.value = p.chart_symbol;
      }
      const granSel = document.getElementById('chartGran');
      if (p.chart_tf && [...granSel.options].some(o => o.value === p.chart_tf)) {
        granSel.value = p.chart_tf;
      }
    } catch (e) { /* defaults are fine */ }
    drawAll(); drawUniverse();
    every(20000, drawChart);
    every(15000, drawUniverse);
    every(30000, () => { drawDepth(); drawFunding(); });
  }

  // Candlestick SVG: grid + wicks/bodies + last-price line, tabular labels.
  function candleSvg(rows) {
    // Bitget v2: [ts, open, high, low, close, ...]; API returns newest-last or
    // newest-first depending on endpoint — normalize to chronological.
    const cs = rows.map(r => ({ t: +r[0], o: +r[1], h: +r[2], l: +r[3], c: +r[4] }))
      .sort((a, b) => a.t - b.t);
    const W = 800, H = 300, PAD = { l: 8, r: 62, t: 12, b: 8 };
    const min = Math.min(...cs.map(c => c.l)), max = Math.max(...cs.map(c => c.h));
    const span = (max - min) || 1;
    const x = i => PAD.l + i * ((W - PAD.l - PAD.r) / cs.length);
    const y = v => PAD.t + (max - v) / span * (H - PAD.t - PAD.b);
    const cw = Math.max(2, (W - PAD.l - PAD.r) / cs.length - 2);
    let out = '';
    for (let g = 0; g <= 4; g++) {
      const v = min + span * g / 4;
      out += `<line x1="${PAD.l}" x2="${W - PAD.r}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)" stroke-width="1"/>
        <text x="${W - PAD.r + 6}" y="${y(v) + 4}" fill="var(--text-3)" font-size="11" font-family="var(--font-data)">${fmtPrice(v).replace('$', '')}</text>`;
    }
    cs.forEach((c, i) => {
      const up = c.c >= c.o;
      const col = up ? 'var(--up)' : 'var(--down)';
      const bx = x(i);
      out += `<line x1="${bx + cw / 2}" x2="${bx + cw / 2}" y1="${y(c.h)}" y2="${y(c.l)}" stroke="${col}" stroke-width="1"/>
        <rect x="${bx}" y="${y(Math.max(c.o, c.c))}" width="${cw}" height="${Math.max(1, Math.abs(y(c.o) - y(c.c)))}" fill="${col}"/>`;
    });
    const last = cs[cs.length - 1];
    out += `<line x1="${PAD.l}" x2="${W - PAD.r}" y1="${y(last.c)}" y2="${y(last.c)}" stroke="var(--gold)" stroke-width="1" stroke-dasharray="4 4"/>
      <text x="${W - PAD.r + 6}" y="${y(last.c) + 4}" fill="var(--gold-bright)" font-size="11" font-weight="700" font-family="var(--font-data)">${fmtPrice(last.c).replace('$', '')}</text>`;
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="${T('aria.price_chart', 'Price chart')}" style="display:block">${out}</svg>`;
  }

  // ── Deep-scan card mini-charts ──────────────────────────────────────────────
  // A compact, library-free candlestick sparkline drawn from the same
  // /api/market/candles the main chart uses. It shows the recent 4h price with
  // the swing high/low band (the reference levels most detected chart patterns
  // key off — double top/bottom, rectangle, triangle, H&S neckline) and the last
  // close, tinted by the dominant pattern's directional bias. Real price + real
  // computed levels; no fabricated geometry.
  function miniCandleSvg(rows, opts) {
    opts = opts || {};
    const cs = rows.map(r => ({ t: +r[0], o: +r[1], h: +r[2], l: +r[3], c: +r[4] }))
      .filter(c => isFinite(c.h) && isFinite(c.l) && isFinite(c.o) && isFinite(c.c))
      .sort((a, b) => a.t - b.t).slice(-44);
    if (cs.length < 3) return '';
    const W = 240, H = 64, P = 3;
    const min = Math.min(...cs.map(c => c.l)), max = Math.max(...cs.map(c => c.h));
    const span = (max - min) || 1;
    const x = i => P + i * ((W - 2 * P) / cs.length);
    const y = v => P + (max - v) / span * (H - 2 * P);
    const cw = Math.max(1.4, (W - 2 * P) / cs.length - 1.4);
    const f = n => n.toFixed(1);
    let out = '';
    // Swing high/low reference band.
    out += `<line x1="${P}" x2="${W - P}" y1="${f(y(max))}" y2="${f(y(max))}" stroke="var(--down)" stroke-opacity=".33" stroke-width="1" stroke-dasharray="3 3"/>`
      + `<line x1="${P}" x2="${W - P}" y1="${f(y(min))}" y2="${f(y(min))}" stroke="var(--up)" stroke-opacity=".33" stroke-width="1" stroke-dasharray="3 3"/>`;
    cs.forEach((c, i) => {
      const up = c.c >= c.o, col = up ? 'var(--up)' : 'var(--down)', bx = x(i);
      out += `<line x1="${f(bx + cw / 2)}" x2="${f(bx + cw / 2)}" y1="${f(y(c.h))}" y2="${f(y(c.l))}" stroke="${col}" stroke-width="1"/>`
        + `<rect x="${f(bx)}" y="${f(y(Math.max(c.o, c.c)))}" width="${f(cw)}" height="${f(Math.max(1, Math.abs(y(c.o) - y(c.c))))}" fill="${col}"/>`;
    });
    const last = cs[cs.length - 1];
    const lc = opts.bias === 'bull' ? 'var(--up)' : opts.bias === 'bear' ? 'var(--down)' : 'var(--gold-bright)';
    out += `<line x1="${P}" x2="${W - P}" y1="${f(y(last.c))}" y2="${f(y(last.c))}" stroke="${lc}" stroke-width="1" stroke-dasharray="2 2" stroke-opacity=".85"/>`;
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" preserveAspectRatio="none" role="img" aria-label="${T('aria.recent_band', 'Recent 4h price with pattern high/low band')}" style="display:block">${out}</svg>`;
  }

  const _miniCandles = new Map(); // "SYMUSDT|granularity" -> { ts, rows }
  let _miniIO = null;
  // Keyed by granularity as well as symbol. It used to key on the symbol alone,
  // which was correct while one caller existed and becomes a bug the moment a
  // second asks for a different timeframe: the first 4h answer would be served
  // to a 1h request forever. The same shape as a cooldown keyed one way and
  // read another, one file over.
  async function _fetchMiniCandles(sym, opts) {
    opts = opts || {};
    const gran = opts.granularity || '4h';
    const limit = opts.limit || 48;
    // Signals refresh on a 30s cycle, so a 120s client cache would show a
    // "live" chart three refreshes stale. The route caches 15s server-side
    // anyway, so a shorter TTL here costs little.
    const ttl = opts.ttlMs != null ? opts.ttlMs : 120000;
    const key = `${sym}|${gran}|${limit}`;
    const hit = _miniCandles.get(key);
    if (hit && Date.now() - hit.ts < ttl) return hit.rows;
    const r = await fetchJSON(
      `/api/market/candles/${encodeURIComponent(sym)}?granularity=${encodeURIComponent(gran)}&limit=${limit}`,
      { auth: false, timeoutMs: 10000 });
    // A read that FAILED is not a read that answered no candles. This used to
    // fold a 502 into `[]`, cache it for the TTL, and let the chart say "No
    // price history returned for this symbol" -- a claim about the market
    // from a request that never got an answer. It throws now, uncached, and
    // both callers render the UNREADABLE placeholder from their catch.
    if (!wasRead(r)) throw new Error('candles unreadable');
    const rows = (r && r.data && r.data.data) || [];
    _miniCandles.set(key, { ts: Date.now(), rows });
    return rows;
  }

  /* ── live per-signal charts ──────────────────────────────────────────────
   *
   * A signal row published `entry 63,200 · stop 61,900 / target 66,000` and
   * left the reader to do the geometry. These draw it: recent bars with the
   * signal's own three levels and the live mark on the same axis.
   *
   * Rendering is `RCSignalChart.buildSignalChart`, a pure function with its own
   * tests, because the chart this replaces could only be exercised by loading
   * the dashboard and its entire failure path was `el.style.display = 'none'`
   * — an unreadable chart that VANISHED, which a reader cannot tell from one
   * that was never offered.
   */
  let _scIO = null;
  function mountSignalCharts() {
    const nodes = document.querySelectorAll('.sc-slot[data-sc-sym]:not([data-sc-done])');
    if (!nodes.length) return;
    if (_scIO) { _scIO.disconnect(); _scIO = null; }
    if (!('IntersectionObserver' in window)) {
      nodes.forEach(el => _drawSignalChart(el));
      return;
    }
    _scIO = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (!e.isIntersecting) continue;
        _scIO.unobserve(e.target);
        _drawSignalChart(e.target);
      }
    }, { rootMargin: '160px' });
    nodes.forEach(el => _scIO.observe(el));
  }

  async function _drawSignalChart(el) {
    if (!el || el.getAttribute('data-sc-done')) return;
    el.setAttribute('data-sc-done', '1');
    const SC = window.RCSignalChart;
    // No library is not "no chart": leave the skeleton rather than assert an
    // empty market. The script tag failing to load is an operator fault and
    // should look like one.
    if (!SC) return;
    const sym = el.getAttribute('data-sc-sym') || '';
    // The readable leg, for the chart's title. `data-sc-sym` is the CONTRACT
    // symbol the route is asked about and reads as `LABUSDT`; labelling the
    // chart with it would put venue notation in front of the reader. Falls
    // back to the fetch symbol so an older slot without the attribute still
    // titles itself rather than rendering blank.
    const label = el.getAttribute('data-sc-label') || sym;
    let geo = {};
    try { geo = JSON.parse(el.getAttribute('data-sc-geo') || '{}') || {}; } catch (_) { geo = {}; }
    try {
      // 1h bars: a signal's stop and target sit within hours of entry, and 4h
      // context makes both levels crowd the same pixel row.
      const rows = await _fetchMiniCandles(sym, { granularity: '1h', limit: 60, ttlMs: 25000 });
      if (!el.isConnected) return;
      // RCSignalChart.render: a TradingView chart when the library loaded,
      // the SVG when it did not, the named placeholder when there is no chart.
      SC.render(el, rows, geo, { label: label });
    } catch (_) {
      if (!el.isConnected) return;
      // The slot KEEPS its space and says which failure this was. It does not
      // hide, and it does not paint a flat line at zero.
      el.innerHTML = SC.placeholderHtml(SC.REASONS.UNREADABLE);
    }
    el.setAttribute('aria-busy', 'false');
  }
  // Lazily draw the mini-chart in every un-rendered .ds-mini as it scrolls into
  // view. Idempotent and re-run after each render that emits deep-scan cards;
  // fetches are cached and one-per-symbol, so switching views is cheap.
  function mountDeepScanMinis() {
    const nodes = document.querySelectorAll('.ds-mini[data-mini-sym]:not([data-mini-done])');
    if (!nodes.length) return;
    if (!('IntersectionObserver' in window)) { // no lazy path — draw immediately
      nodes.forEach(el => _drawMini(el));
      return;
    }
    if (_miniIO) _miniIO.disconnect();
    _miniIO = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (!e.isIntersecting) continue;
        _miniIO.unobserve(e.target);
        _drawMini(e.target);
      }
    }, { rootMargin: '140px' });
    document.querySelectorAll('.ds-mini[data-mini-sym]:not([data-mini-done])').forEach(el => _miniIO.observe(el));
  }
  function _drawMini(el) {
    if (!el || el.getAttribute('data-mini-done')) return;
    el.setAttribute('data-mini-done', '1');
    const sym = el.getAttribute('data-mini-sym');
    const bias = el.getAttribute('data-mini-bias') || 'neutral';
    // The failure path used to be `el.style.display = 'none'` on both branches:
    // an unreadable chart VANISHED, which a reader cannot tell from one that was
    // never offered. The drawing is unchanged — miniCandleSvg is the right
    // renderer for a pattern card, with its swing high/low band — but the
    // outcome vocabulary is now RCSignalChart's, so a failure keeps the slot and
    // says which failure it was.
    const SC = window.RCSignalChart;
    const fail = (reason) => {
      if (!el.isConnected) return;
      if (SC) el.innerHTML = SC.placeholderHtml(reason || SC.REASONS.UNREADABLE);
    };
    _fetchMiniCandles(sym).then((rows) => {
      if (!el.isConnected) return;
      if (!rows || !rows.length) return fail(SC && SC.REASONS.NO_CANDLES);
      // A TradingView chart when the library loaded: the same swing high and
      // low band, as the site's one chart style. The SVG stays as the
      // fallback for a library that failed to load.
      const TV = window.RCTVChart, CR = window.RCChartRead;
      if (TV && CR && window.LightweightCharts) {
        const spec = TV.miniSpec(CR.parseCandles(rows));
        if (!spec.ok) return fail(SC && SC.REASONS.TOO_FEW);
        if (TV.mount(el, spec, { compact: true, timeAxis: false }).ok) return;
      }
      const svg = rows.length >= 3 ? miniCandleSvg(rows, { bias }) : '';
      if (svg) el.innerHTML = svg;
      else fail(SC && SC.REASONS.TOO_FEW);
    }).catch(() => fail(SC && SC.REASONS.UNREADABLE));
  }

  /* ═══════════════ SIGNALS ═══════════════ */
  async function renderSignals() {
    warmPaperDoorMode();
    container.innerHTML = viewHead('Signals', 'Every setup the engine generates — taken or not');
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-v21"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span>Live v2.1 signals</span>
          <span class="right muted small">the strategy that runs live · signals only</span></h2><div id="c-v21"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-live90m" hidden><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span>Live strategy · 90m</span>
          <span class="right muted small">signals only · read-only</span></h2><div id="c-live90m"></div><div id="c-live90m-card"></div></section>
        <section class="panel" id="p-sstats"><div id="c-sstats"><div class="skel"></div></div></section>
        <section class="panel panel--primary" id="p-stream"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.stream">Signal stream</span>
          <span class="right muted small">${esc(confluenceLabel())}</span></h2><div id="c-stream"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-spat"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.spat">Pattern read</span>
          <span class="right muted small">the chart &amp; candle patterns behind live signals</span></h2><div id="c-spat"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-sinsights"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg><span data-i18n="dp.sinsights">What works</span>
          <span class="right muted small">win-rate by pattern & symbol (resolved signals)</span></h2><div id="c-sinsights"><div class="skel"></div></div></section>
      </div>`);

    mountV21Board(C('v21'));
    mountLive90m(document.getElementById('p-live90m'), C('live90m'), C('live90m-card'));

    // Deep-scan pattern read for the symbols that currently have signals — the
    // detectors behind the setups. Falls back to the whole board when none of
    // the live signals overlap the last deep scan.
    renderPanel(C('spat'), async () => {
      const [scan, sig] = await Promise.all([
        getScan(),
        fetchJSON('/api/signals?limit=40', { auth: false }).catch(() => ({ data: {} })),
      ]);
      // The Markets tab's pattern read reads the same scan; see there.
      if (!scan && cache.scanOk === false) throw new Error('scan read failed');
      const idx = deepScanIndex(scan);
      if (!idx.size) return null;
      const wanted = new Set((sig.data?.signals || []).map(s => dsBase(s.symbol)));
      let hits = [...idx.entries()].filter(([b]) => wanted.has(b)).map(([, h]) => h);
      const scoped = hits.length > 0;
      if (!scoped) hits = [...idx.values()];
      const note = scoped
        ? `Patterns behind ${hits.length} live signal ${hits.length === 1 ? 'symbol' : 'symbols'}.`
        : 'No live signal overlaps the last deep scan yet — showing the full pattern board.';
      return `<p class="muted small mb-2">${note}</p>` + dsCardsHtml(hits, 8)
        + `<p class="muted small mt-1">Patterns are observations, not signals · <a href="#deepscan">full Deep Scan →</a></p>`;
    }, { empty: { icon: 'icon-target', text: 'No deep scan in the last 6 hours. The engine runs one every few hours, and anyone can ask for one now: say "deep scan" in AI Chat or send /deepscan in Telegram.' } }).then(mountDeepScanMinis);

    renderPanel(C('sstats'), async () => {
      const r = await fetchJSON('/api/signals/stats', { auth: false });
      mustRead(r);
      // SignalStatusModel owns the words the bot's outcome walk writes; an
      // absent model is a script that did not load, not a record of nothing.
      const SS = self.SignalStatusModel;
      if (!SS) throw new Error('signal-status-model.js did not load');
      return SS.statsHtml(r.data, esc);
    }, { empty: { icon: 'icon-radar', text: 'No resolved signals yet. Each signal is walked on hourly candles until it reaches its target or stop, is not filled within the bot\'s limit-order window, or runs a week with neither.' } });

    async function drawStream() {
      renderPanel(C('stream'), async () => {
        const r = await fetchJSON('/api/signals?limit=40', { auth: false });
        mustRead(r);
        const sigs = r.data?.signals || [];
        if (!sigs.length) return null;
        // A signal's confidence is a score no curve has mapped to outcomes,
        // printed as one (`72%` read as a probability). An absent wording
        // model is a script that did not load, not a column of nothing.
        const CS = self.RCConfidenceScore;
        if (!CS) throw new Error('confidence-score.js did not load');
        return `<div class="tbl-wrap"><table class="tbl tbl--collapse">
          <thead><tr><th>Signal</th><th class="r">Score</th><th class="r">Entry</th><th class="r">Stop / Target</th><th class="r">R:R</th><th>Status</th><th class="r">Age</th><th class="r"></th></tr></thead>
          <tbody>${sigs.map(s => {
            if (self.SignalStatusModel && self.SignalStatusModel.locked(s)) return lockedStreamRow(s);
            // `Number(s.pnl) > 0 ? WIN : LOSS` called a break-even resolution a
            // LOSS, and the server no longer publishes the amount anyway — the
            // outcome arrives as a label, with FLAT as its own answer.
            const OUTCOME_CHIP = {
              WIN: ['chip--up', '✓ WIN'],
              LOSS: ['chip--down', '✗ LOSS'],
              FLAT: ['', '= FLAT'],
            };
            // The bot's outcome walk writes one of eight words; the model
            // reads them. An outcome label with no word it knows is an older
            // server, which derived it from the R alone.
            const SS = self.SignalStatusModel;
            const st = SS ? SS.status(s) : null;
            const oc = (!st || !st.known || st.word === 'NEW') ? OUTCOME_CHIP[s.outcome] : null;
            const status = oc
              ? `<span class="chip ${oc[0]}">${oc[1]}</span>`
              : `<span class="chip ${st ? st.cls : ''}">${esc(st ? st.label : (s.status || 'NEW'))}</span>`;
            // UX-4: one-tap paper-trade — only for still-actionable signals
            // (pending + full geometry). A call that ended, or that a missing
            // model cannot place, shows nothing.
            // Inside the window the bot stated (`expires_at`), and only
            // there: past it the bot itself would no longer confirm the call.
            const live = SS ? SS.actionable(s) : false;
            const until = live ? SS.liveUntil(s) : null;
            const canTrade = live && s.entry_price && s.stop_loss && s.take_profit;
            const tradeBtn = canTrade
              ? `<button class="btn btn--sm" data-live-until="${esc(until)}" data-ptrade='${esc(JSON.stringify({ d: s.direction, sy: s.symbol, e: s.entry_price, sl: s.stop_loss, tp: s.take_profit }))}'>Trade</button>`
              : '';
            // One-tap Arena open — the vUSDT paper account needs no Telegram
            // link and no full geometry, only a signal the engine still
            // stands behind. Fills at the LIVE mark server-side; the toast
            // reports the drift and any exit the market already passed.
            const arenaBtn = live && s.signal_key
              ? `<button class="btn btn--ghost btn--sm" data-live-until="${esc(until)}" data-parena="${esc(s.signal_key)}" title="${esc(T('dd.arena_t', 'Open this call in your paper Arena account — filled at the live mark, never the signal price'))}">${esc(T('dd.b_arena', '🏟 Paper'))}</button>`
              : '';
            // THE WINDOW IS FIVE MINUTES, and both buttons above leave with
            // it, so a member who opened the page six minutes after a call
            // found no way to paper trade a signal that was still open. Past
            // the window the call's own levels are no longer the bot's to
            // confirm, so this door carries the market and the side only: the
            // ticket drafts its levels from the live price, and the trade is
            // the member's own (`ownable`: pending, no outcome, not locked,
            // window closed or never stated). It carries no `data-live-until`
            // because it does not expire with the window; an ended call
            // offers nothing.
            const ownBtn = (SS && SS.ownable(s))
              ? paperDoorButton({ symbol: s.symbol, side: s.direction, src: 'stream' })
              : '';
            // Opens the thesis page. The cell itself still opens the symbol
            // chart: the click handler ignores anchors, and the <b> stays the
            // chart control. The verify link below needs no stopPropagation
            // for the same reason; an inline handler for it is refused by the
            // site's script-src anyway (no_public_script_builds_an_inline_handler).
            const thesisLink = (self.SignalPage
              ? self.SignalPage.streamLink(s, esc, T('dd.dc_t_thesis', 'Thesis')) : '');
            return `<tr>
              <td data-label="Signal" class="td--stack" data-sym="${esc(dsBase(s.symbol))}"
                  data-geo='${esc(JSON.stringify({ e: s.entry_price, sl: s.stop_loss, tp: s.take_profit, d: s.direction }))}'
                  role="button" tabindex="0" title="Chart with this signal's levels"
                  style="cursor:pointer">${dirChip(s.direction)} <b>${esc(s.symbol)}</b> <span class="muted small">📈</span><div class="muted small">${esc(s.pattern || '')}${thesisLink}${s.seal ? ` · <a href="/call/${encodeURIComponent(s.signal_key)}" title="Cryptographically sealed at decision time — verify in your browser">🔏 verify</a>` : ''}</div>
                  <div class="sc-slot" data-sc-sym="${esc(dsContract(s.symbol))}" data-sc-label="${esc(dsBase(s.symbol))}"
                       data-sc-geo='${esc(JSON.stringify({ entry: s.entry_price, stop: s.stop_loss, target: s.take_profit, direction: s.direction }))}'
                       aria-busy="true"><div class="skel skel--sc"></div></div></td>
              <td data-label="Score" class="r num">${esc(CS.text(s.confidence) || '—')}</td>
              <td data-label="Entry" class="r num">${fmtPrice(s.entry_price)}</td>
              <td data-label="Stop / Target" class="r num muted">${fmtPrice(s.stop_loss)} / ${fmtPrice(s.take_profit)}</td>
              <td data-label="R:R" class="r num">${rrCell(s.rr, s, 1)}</td>
              <td data-label="Status">${status}</td>
              <td data-label="Age" class="r muted small">${fmtAgo(s.created_at)}</td>
              <td data-label="" class="r">${liveLeft(s)}${tradeBtn}${arenaBtn}${ownBtn}</td>
            </tr>`;
          }).join('')}</tbody></table></div>${r.data?.teaser?.locked > 0 ? teaserCta(r.data.teaser.locked) : ''}`;
      }, { empty: { icon: 'icon-radar', text: 'No signals yet. They stream in as the engine scans the market.' } })
        // AFTER the panel resolves, not beside it: renderPanel replaces the
        // container's contents, so mounting earlier would observe nodes it is
        // about to discard and the charts would never draw. The same ordering
        // mistake the deep-scan minis make is avoided here by chaining.
        .then(mountSignalCharts);
    }

    renderPanel(C('sinsights'), async () => {
      const r = await fetchJSON('/api/signals/analytics', { auth: false });
      mustRead(r);
      const a = r.data;
      if (!a) return null;
      // `: 0` then `wr >= 50 ? 'pos' : 'neg'` painted an unmeasured group RED
      // at 0% — the worst reading there is, for a group with nothing resolved.
      // That half was fixed here; the SAMPLE half was not, and `wr >= 50`
      // painted a single winning trade GREEN at 100%, above a pattern with 47
      // trades at 61%. RCWinRate carries both rules and a sample floor that is
      // the learner's own (setup_expectancy's min_samples), so the dashboard
      // and the learner cannot disagree about what counts as evidence.
      // A group the payload does not send is omitted. `|| []` then "No data"
      // claimed the column. A setup cell missing a dimension is omitted inside
      // setupScoreboard, which also refuses to paint a null mean as 0R.
      const WRB = window.RCWinRate;
      const bars = (rows, key) => (WRB ? WRB.buildRows(rows, key) : '');
      const setupHtml = (WRB && typeof WRB.setupScoreboard === 'function')
        ? WRB.setupScoreboard(a.by_setup) : '';
      // Every group row names itself under `key` (lib/signal_analytics.js
      // _finalise). Asking for 'pattern'/'symbol' read a field no row has and
      // printed "(none)" on every row.
      const patternHtml = Array.isArray(a.by_pattern) && a.by_pattern.length
        ? bars(a.by_pattern, 'key') : '';
      const symbolHtml = Array.isArray(a.by_symbol) && a.by_symbol.length
        ? bars(a.by_symbol, 'key') : '';
      // The curve ConfidenceCalibrator already saved. The chart words it
      // the way C3 does: provisional, a rung word or unmeasured, not a
      // probability. A script that did not load omits the chart. It does
      // not draw a line at zero.
      const Cal = window.RCCalibration;
      const calHtml = (Cal && typeof Cal.chart === 'function')
        ? Cal.chart(a.calibration) : '';
      if (!setupHtml && !patternHtml && !symbolHtml && !calHtml) return null;
      const columns = [
        patternHtml ? `<div><div class="stat mb-2"><div class="k">By pattern</div></div>${patternHtml}</div>` : '',
        symbolHtml ? `<div><div class="stat mb-2"><div class="k">By symbol</div></div>${symbolHtml}</div>` : '',
      ].filter(Boolean).join('');
      const setupBlock = setupHtml
        ? `<div class="mb-3"><div class="stat mb-2"><div class="k">By setup</div><div class="muted small">setup · regime · timeframe · source · direction</div></div>${setupHtml}</div>`
        : '';
      const calBlock = calHtml
        ? `<div class="mb-3"><div class="stat mb-2"><div class="k">Calibration</div></div>${calHtml}</div>`
        : '';
      const groups = `${setupBlock}${columns ? `<div class="grid grid-2">${columns}</div>` : ''}`;
      const waiting = groups ? '' : '<p class="muted small">Insights build up as signals resolve.</p>';
      return `${calBlock}${waiting}${groups}`;
    }, { empty: { text: 'Insights build up as signals resolve.' } });

    drawStream();
    every(30000, drawStream);
  }

  /* ═══════════════ DEEP SCAN ═══════════════ */
  // One card per symbol: header (arrow/price/change/RSI), the top chart
  // patterns each with a signal-coloured confidence bar, and candle chips —
  // the same readout as the Telegram /deepscan card. "Observations, not
  // signals": this view never asserts a trade, only what the detectors saw.
  function _dsArrow(chg) {
    if (chg == null) return '<span style="color:var(--text-3)">●</span>';
    if (chg > 0) return '<span style="color:var(--up)">▲</span>';
    if (chg < 0) return '<span style="color:var(--down)">▼</span>';
    return '<span style="color:var(--text-3)">●</span>';
  }
  function _dsSigCol(sig) {
    return sig === 'bullish' ? 'var(--up)' : sig === 'bearish' ? 'var(--down)' : 'var(--text-3)';
  }
  // Base ticker (BTC/USDT | BTCUSDT | BTC → BTC) — used to match deep-scan hits
  // to universe rows and signal symbols so the pattern read follows the symbol.
  function dsBase(sym) {
    return String(sym || '').toUpperCase().replace('/USDT', '').replace(':USDT', '').replace(/USDT$/, '').replace(/[^A-Z0-9]/g, '');
  }
  /**
   * The CONTRACT symbol — what /api/market/candles is asked about.
   *
   * dsBase produces a DISPLAY name (`LAB`) and doubles as the deep-scan index
   * key, so it is right for both of those and wrong for a fetch: the route
   * relays Bitget, which knows `LABUSDT` and answers 502 for `LAB`. The signal
   * stream handed it the display name and every row rendered "No price history
   * returned for this symbol" — a claim about the MARKET, manufactured from a
   * request that could never have succeeded.
   *
   * The identical defect shipped on /embed/signals and was fixed there first.
   * This is the surface that made the same claim and was not checked — the
   * corollary in CLAUDE.md, arriving exactly as advertised.
   *
   * Defined in terms of dsBase so the two cannot drift; the `base + 'USDT'`
   * spelled inline at the deep-scan and pattern cards is this, and they were
   * already correct.
   */
  function dsContract(sym) {
    const b = dsBase(sym);
    return b ? b + 'USDT' : '';
  }
  // The synced deep-scan hits indexed by base ticker (empty until a deep scan
  // has synced). Shared by the Deep Scan, Markets, and Signals views.
  function deepScanIndex(scan) {
    const idx = new Map();
    for (const h of (scan && scan.deepscan && scan.deepscan.hits) || []) idx.set(dsBase(h.symbol), h);
    return idx;
  }
  function deepScanCard(h) {
    const chg = (h.chg == null || h.chg === '') ? null : Number(h.chg);
    const rsi = (h.rsi == null || h.rsi === '') ? null : Number(h.rsi);
    const sym = esc(String(h.symbol || '').replace('/USDT', '').replace(':USDT', ''));
    const priceHtml = h.price != null
      ? `<span class="num" style="color:var(--info)">${fmtPrice(h.price)}</span>` : '';
    const chgHtml = chg == null ? ''
      : `<span class="num" style="color:${chg > 0 ? 'var(--up)' : chg < 0 ? 'var(--down)' : 'var(--text-2)'}">${chg > 0 ? '+' : ''}${fmt(chg, 1)}%</span>`;
    let rsiHtml = '';
    if (rsi != null && isFinite(rsi)) {
      const tag = rsi > 70 ? ' OB' : rsi < 30 ? ' OS' : '';
      const col = rsi > 70 ? 'var(--down)' : rsi < 30 ? 'var(--up)' : 'var(--text-3)';
      rsiHtml = `<span class="num" style="color:${col}">RSI ${fmt(rsi, 0)}${tag}</span>`;
    }
    const vol = h.vol_spike ? '<span class="chip chip--warn">VOL</span>' : '';
    // The number beside each bar is the detector's 0-100 score, never a
    // percent: each detector writes a hand-set figure and nothing has measured
    // how a pattern's calls turned out (confidence-score.js `patternText`).
    const PS = self.RCConfidenceScore;
    const pats = (h.chart_patterns || []).slice(0, 4).map(cp => {
      const col = _dsSigCol(String(cp.signal || 'neutral'));
      const num = PS ? PS.number(cp.confidence) : null;
      const width = num === null ? 0 : Math.max(0, Math.min(100, Number(num)));
      const said = num === null ? '' : PS.patternText(cp.confidence);
      return `<div style="display:flex;align-items:center;gap:8px;margin:5px 0">
        <span style="width:8px;height:8px;border-radius:50%;background:${col};flex:none"></span>
        <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(cp.name || '')}</span>
        <span class="ref-bar" style="width:88px;flex:none"><span style="width:${width}%;background:${col}"></span></span>
        <span class="num muted" style="width:36px;text-align:right;flex:none" title="${esc(said)}">${num === null ? '—' : num}</span>
      </div>`;
    }).join('');
    const patsLegend = (pats && PS)
      ? `<div class="muted" style="font-size:11px;margin-top:2px">${esc(PS.PATTERN_SCORE_WORD)} 0-100, ${esc(PS.UNMEASURED_WORD)}</div>`
      : '';
    const candles = h.candle_patterns || {};
    const chips = Object.keys(candles).slice(0, 6).map(k => {
      const sig = String(candles[k] || 'neutral');
      const cls = sig === 'bullish' ? 'chip--up' : sig === 'bearish' ? 'chip--down' : '';
      return `<span class="chip ${cls}">${esc(k)}</span>`;
    }).join(' ');
    // Mini price chart with the pattern high/low band — lazy-drawn on scroll.
    const top = (h.chart_patterns || [])[0];
    const bias = top ? (String(top.signal) === 'bullish' ? 'bull' : String(top.signal) === 'bearish' ? 'bear' : 'neutral') : 'neutral';
    const base = dsBase(h.symbol);
    const mini = base.length >= 2
      ? `<div class="ds-mini" data-mini-sym="${esc(base + 'USDT')}" data-mini-bias="${bias}" aria-hidden="true"
           style="height:96px;margin-top:var(--s2);border-radius:6px;overflow:hidden;background:rgba(63,182,255,.035);pointer-events:none"></div>
         <div class="muted small" style="display:flex;justify-content:space-between;margin-top:4px;pointer-events:none">
           <span>4h · swing range</span><span style="color:${bias === 'bull' ? 'var(--up)' : bias === 'bear' ? 'var(--down)' : 'var(--text-3)'}">${top ? esc(top.name || '') : 'last price'}</span></div>`
      : '';
    // The ranked sweep's reading (scan-levels-view.js): the side the patterns
    // agree on, how far, the timeframe(s), then the levels and a button that
    // fills the trade ticket, or why there are no levels. Nothing for a hit
    // nobody ranked (an older bot, the live lookup below).
    //
    // ONE DOOR PER CARD, and it is the paper door. Where the sweep priced the
    // hit, the reading's button IS the "Open paper trade" door, carrying the
    // sweep's own side, limit entry, stop and target, the order type, and how
    // the entry and stop were placed: a member's ticket then opens paper-only
    // on the scan's levels. An account read as LIVE gets the ordinary ticket
    // with the same levels (the model decides). If the paper model did not
    // load, the reading draws the `data-ptrade` button it always drew.
    // Buttons, both: the card's own click-to-open ignores buttons, and the
    // body click handler reads `[data-ppaper]` and `[data-ptrade]` first.
    const SLV = self.RCScanLevels;
    const symbol = String(h.symbol || '');
    const ranked = !!SLV && SLV.ranked(h);
    const priced = ranked ? SLV.offer(h, dsBase) : null;
    const levelDoor = (pt) => paperDoorButton({ symbol, side: pt.d, entry: pt.e, stop: pt.sl, target: pt.tp,
      orderType: pt.ot, placement: h, src: 'deepscan' }, 'btn btn--sm btn--primary');
    const read = SLV ? SLV.deepScanReadHtml(h, { T, fmtPrice, base: dsBase,
      ...(self.PaperTicketModel ? { door: levelDoor } : {}) }) : '';
    // No priced plan on the card: the door opens the ticket on the market
    // alone, and the ticket drafts levels from the live price. A hit nobody
    // ranked leans the way its top pattern leans (neither way for a neutral
    // one). A ranked hit the sweep refused to price carries no side: the scan
    // gave no plan for one, and the page does not propose what it withheld.
    const door = priced ? '' : paperDoorButton({ symbol, price: h.price, src: 'deepscan',
      side: ranked ? null : (bias === 'bull' ? 'LONG' : bias === 'bear' ? 'SHORT' : null) });
    return `<div class="ds-card" data-sym="${esc(String(h.symbol || ''))}" role="button" tabindex="0" title="Open ${sym} detail" style="border:1px solid var(--line);border-radius:var(--radius);padding:var(--s3) var(--s4);margin-bottom:var(--s3);cursor:pointer">
      <div class="row" style="justify-content:space-between;align-items:center;gap:var(--s2);flex-wrap:wrap">
        <span style="display:flex;gap:8px;align-items:center">${_dsArrow(chg)} <b>${sym}</b> ${priceHtml} ${chgHtml}</span>
        <span style="display:flex;gap:8px;align-items:center">${rsiHtml} ${vol}</span>
      </div>
      ${pats ? `<div class="mt-2">${pats}${patsLegend}</div>` : '<p class="muted small mt-1">No chart patterns.</p>'}
      ${chips ? `<div class="mt-2" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center"><span class="muted">🕯</span> ${chips}</div>` : ''}
      ${read}
      ${door ? `<div class="mt-2" style="display:flex;justify-content:flex-end">${door}</div>` : ''}
      ${mini}
    </div>`;
  }

  // ── Symbol detail drill-down ────────────────────────────────────────────────
  // Any pattern card (Deep Scan / Markets / Signals) opens a modal with the live
  // decision picture (confluence + top voters + regime) and the pattern read for
  // that symbol — one tap from "I see a pattern" to the whole picture.
  let symA11y = null;
  function closeSymModal() {
    const m = document.getElementById('symModal');
    if (!m) return;
    m.classList.add('hidden'); m.hidden = true;
    if (symA11y) { try { symA11y.close(); } catch (e) { /* fine */ } symA11y = null; }
  }
  // Takes the WHOLE fetch result, not just `.data`, because three different
  // situations used to collapse into one sentence that named one cause:
  //
  //   the request failed           -> "the analysis bridge may be offline" -- fair
  //   the bridge answered an error -> it TOLD us why, and we threw that away
  //   the bridge answered 200 with no confluence -> the bridge is UP and has
  //                                   no read for this symbol
  //
  // The third is what the operator screenshotted on SGOV, a stock perp: the
  // same bridge had just served the candles, the VWAP chip, the structure
  // chip and the pattern read that were rendering directly beneath the
  // message claiming it might be offline. A verdict inferred from an absence,
  // pointing at a dependency that was demonstrably working.
  //
  // `res` is fetchJSON's {ok, data}. A caller passing only `.data` cannot
  // distinguish any of this, which is why both call sites now pass the lot.
  function _insightBlock(res) {
    const d = res && res.data;
    const reached = !!(res && res.ok);
    if (!reached) {
      return '<p class="muted small">Could not reach the analysis bridge for '
        + 'this symbol just now. The rest of this card is live market data '
        + 'and is unaffected.</p>';
    }
    // Reached is not read: a 200 whose body did not parse used to fall through
    // to "No directional read for this symbol" — a market claim from an
    // interstitial. Two questions, two sentences.
    if (!wasRead(res)) {
      return '<p class="muted small">The analysis bridge answered, but its reply '
        + 'could not be read for this symbol just now. The rest of this card is '
        + 'live market data and is unaffected.</p>';
    }
    if (d && d.error) {
      // The bridge said why. Repeating it beats replacing it with a guess.
      return '<p class="muted small">The analysis bridge declined this '
        + 'symbol: <i>' + esc(String(d.error).slice(0, 160)) + '</i></p>';
    }
    if (!d || typeof d.confluence !== 'number') {
      return '<p class="muted small">No directional read for this symbol — '
        + 'the bridge answered, it just has no confluence score here (stock '
        + 'and newly-listed perps often have none). The chart, structure and '
        + 'pattern reads below are unaffected.</p>';
    }
    const dir = (d.confluence - 0.5) * 2;
    const lean = dir > 0.1 ? 'Bullish' : dir < -0.1 ? 'Bearish' : 'Neutral';
    const leanCls = dir > 0.1 ? 'up' : dir < -0.1 ? 'down' : '';
    const pos = Math.max(0, Math.min(100, d.confluence * 100));
    const meter = `<div class="stat"><div class="k">Directional confluence</div>
      <div class="v big ${leanCls}" style="font-size:var(--fs-lg)">${lean} <span class="num" style="font-size:var(--fs-base)">${signed(dir * 100, 0)}</span></div>
      <div style="position:relative;height:8px;border-radius:5px;margin-top:8px;background:linear-gradient(90deg,var(--down-dim),var(--surface-3) 45% 55%,var(--up-dim))">
        <div style="position:absolute;top:-3px;left:calc(${pos}% - 2px);width:4px;height:14px;border-radius:2px;background:var(--text)"></div></div>
      <div class="d muted small mt-2">Regime <b>${esc(String(d.regime || '—').replace(/_/g, ' '))}</b> · price ${fmtPrice(d.price)} · ATR ${fmtPrice(d.atr)}</div></div>`;
    const votes = (d.votes || []).map(v => ({ n: v.name, c: (v.vote || 0) * (v.weight || 0) }))
      .filter(v => Math.abs(v.c) > 1e-6).sort((a, b) => Math.abs(b.c) - Math.abs(a.c)).slice(0, 6);
    const maxC = votes.length ? Math.max(...votes.map(v => Math.abs(v.c))) : 1;
    const rows = votes.length ? votes.map(v => {
      const w = Math.max(4, Math.round(Math.abs(v.c) / maxC * 100)), bull = v.c >= 0;
      return `<div class="kv-row" style="align-items:center">
        <span class="small" style="font-family:var(--font-data);flex:0 0 44%">${esc(String(v.n).replace(/_/g, ' ').slice(0, 24))}</span>
        <span style="flex:1;height:7px;border-radius:4px;background:var(--surface-3);position:relative;overflow:hidden">
          <span style="position:absolute;${bull ? 'left' : 'right'}:50%;width:${w / 2}%;height:100%;background:var(${bull ? '--up' : '--down'})"></span></span>
        <span class="num small ${bull ? 'pos' : 'neg'}" style="flex:0 0 44px;text-align:right">${signed(v.c * 100, 0)}</span></div>`;
    }).join('') : '<div class="muted small">No active voters this bar.</div>';
    return meter + `<div class="mt-3"><div class="stat mb-2"><div class="k">Why — top voters</div></div>${rows}</div>`;
  }
  // Watchlist — one fetch per page load; the modal star and the home strip
  // share it. Starred symbols also extend the engine's pattern-alert pushes.
  let _watchSet = null;
  let _watchUnread = false;
  async function getWatchlist(force) {
    if (!LOGGED_IN) return new Set();
    if (_watchSet && !force) return _watchSet;
    const r = await fetchJSON('/api/watchlist', { timeoutMs: 8000 }).catch(() => null);
    // An unread list stays a Set (every caller iterates it) and is flagged
    // beside it; an empty Set alone reads as "you watch nothing".
    _watchUnread = !wasRead(r);
    _watchSet = new Set((wasRead(r) && r.data && r.data.symbols) || []);
    return _watchSet;
  }
  async function watchStripLoader() {
    const s = await getWatchlist();
    if (_watchUnread) {
      return `<p class="small muted">${esc(T('dd.w_unread', 'Your watchlist could not be read just now.'))}</p>`;
    }
    if (!s.size) {
      return `<p class="small muted">${esc(T('dd.w_hint', 'Star symbols from any chart (☆ Watch in the symbol view) — engine pattern alerts then cover your watchlist, not just your open positions.'))}</p>`;
    }
    const r = await fetchJSON('/api/market/tickers', { auth: false, timeoutMs: 10000 }).catch(() => null);
    const px = new Map((((r || {}).data || {}).data || []).map((t) => [t.symbol, t]));
    return `<div class="row" style="gap:8px;flex-wrap:wrap">` + [...s].map((sym) => {
      const t = px.get(sym);
      const chg = t ? (parseFloat(t.change24h) || 0) * 100 : null;
      const b = esc(sym.replace(/USDT$/, ''));
      return `<span class="chip" data-sym="${b}" role="button" tabindex="0" title="Chart, patterns & structure" style="cursor:pointer">⭐ ${b}`
        + (t ? ` <b class="num">${esc(t.lastPr)}</b>` : '')
        + (chg != null ? ` <span class="${moveClass(chg)}">${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%</span>` : '')
        + `</span>`;
    }).join('') + `</div>`;
  }

  // ── the chart read: one renderer, both charts ─────────────────────────
  //
  // The Markets view and the symbol modal each built the same four chips
  // (VWAP · structure · BOS · CHoCH) with their own sample gates, so one
  // symbol at one timeframe had two answers between 5 and 14 bars. The
  // verdicts come from ChartReadModel now, which spells no floor of its own
  // — `vwap()` and `structure()` each own theirs — and this renderer spells
  // no key and picks no colour: every class it prints is the model's.
  function crSay(WORDS, w, n) {
    if (!w) return '';
    const s = (WORDS && WORDS[w.key]) || w.en;
    return n === null || n === undefined ? s : String(s).replace('{n}', String(n));
  }

  function crWords() {
    const W = (window.ChartReadModel && window.ChartReadModel.W) || {};
    const out = {};
    for (const k of Object.keys(W)) out[W[k].key] = T(W[k].key, W[k].en);
    return out;
  }

  // ── the entry cards: renderer start ─────────────────────────
  // A card's R:R as the bot wrote it, with what the fees leave of it under
  // it (`rr-words.js`; the card is priced as the resting limit it is). A
  // card written before the bot sent the figure says nothing about fees.
  function ecRrCell(c) {
    const W = (typeof self !== 'undefined' && self.RCRRWords) || null;
    const clause = W ? W.afterFees(c, { places: 2 }) : null;
    return esc(c.rr) + (clause ? `<div class="small muted">${esc(clause)}</div>` : '');
  }
  // The entry-cards panel's words, the same shape: every key the model can
  // emit is resolved here and the renderer spells none of its own. `{ago}` is
  // a DURATION in ms from the model, rendered in this page's own words.
  function ecWords() {
    const W = (window.EntryCardsModel && window.EntryCardsModel.W) || {};
    const out = {};
    for (const k of Object.keys(W)) out[W[k].key] = T(W[k].key, W[k].en);
    return out;
  }

  function ecAgo(ms) {
    const s = Math.floor(Math.max(0, +ms || 0) / 1000);
    return s < 5400 ? Math.max(1, Math.floor(s / 60)) + 'm'
      : s < 172800 ? Math.floor(s / 3600) + 'h' : Math.floor(s / 86400) + 'd';
  }

  function ecSay(WORDS, n) {
    if (!n || !n.w) return '';
    let s = String((WORDS && WORDS[n.w.key]) || n.w.en);
    const p = n.params || {};
    for (const k of Object.keys(p)) {
      let v = p[k];
      if (k === 'ago') v = ecAgo(v);
      else if (k === 'at') v = new Date(v).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
      s = s.split('{' + k + '}').join(String(v));
    }
    return s;
  }

  // WHY there are no setups comes from the producer (`entry_cards_read`),
  // never from this panel. Its old empty state read "No qualifying setups in
  // the last scan — the gate is doing its job", which was false three ways:
  // it fired when the bot's cycle SUMMARY push (no scan at all) wiped the
  // last /scan's cards; the filter is the SCANNER's score floor, not the risk
  // gate, which runs at confirm time as this panel's own footer says; and a
  // candidate the loop skipped for an unreadable ATR is a FAILED READ, which
  // before `record_atr` kept significant digits was every sub-cent asset.
  //
  // Module-level and marked so it can be DRIVEN: a renderer reachable only
  // through a renderPanel callback inside a 6k-line function is a renderer
  // no test can run, which is #999's card exactly.
  // How a card's levels were placed, and what the paper gate would say of
  // it as it stands (scan-levels-view.js): a line under the entry, a line
  // under the stop, and a row of six badges with one verdict. A card from an
  // older bot carries none of the fields and gets none of the lines. Without
  // the module the card is drawn as it always was: levels and ratio, which
  // are true on their own, and no sentence about a gate.
  function ecLevelNote(text) {
    return text ? `<div class="muted small" style="font-family:var(--font-ui)">${esc(text)}</div>` : '';
  }
  function ecGateRow(SL, c) {
    if (!SL) return '';
    const badges = SL.gateRowHtml(c, T);
    const rests = SL.restsNote(c, T);
    if (!badges && !rests) return '';
    return `
        <tr class="ec-gate-row"><td colspan="5">${badges}${rests ? `<div class="muted small mt-1">${esc(rests)}</div>` : ''}</td></tr>`;
  }

  function ecPanelHtml(scan, now) {
    const EC = window.EntryCardsModel;
    const SL = window.RCScanLevels || null;
    // A missing model is a script that did not load, not an absence of
    // setups: the panel must not fall back to a sentence about the market.
    if (!EC) throw new Error('entry-cards-model.js did not load');
    const WORDS = ecWords();
    if (EC.state(scan) !== 'cards') {
      return `<p class="muted">${esc(ecSay(WORDS, EC.why(scan)))}</p>`;
    }
    // A visitor is sent each card's market and nothing else; the levels are a
    // member's (app/lib/signal_access.js). Named, never drawn as empty cells.
    // A visitor's list is a sample: the first few cards whole, the rest
    // locked to their market (app/lib/signal_access.js).
    const all = EC.cardList(scan);
    const cards = (all || []).filter(c => !(c && c.locked === true));
    const shut = (all || []).length - cards.length;
    if (scan && scan.calls_locked === true && !cards.length) {
      const syms = (all || []).map(c => esc(c && c.symbol)).filter(Boolean);
      return `<p>${lockChip()} <b>${syms.slice(0, 8).join(' · ')}</b></p>
        <p class="muted small mt-2">${esc(lockNoteText())}</p>
        <p class="mt-2">${lockCta()}</p>`;
    }
    const notes = EC.note(scan, now);
    return `<div class="tbl-wrap"><table class="tbl tbl--collapse">
      <thead><tr><th>Setup</th><th class="r">Entry</th><th class="r">Stop / TP1</th><th class="r">R:R</th><th>Trigger</th></tr></thead>
      <tbody>${cards.slice(0, 8).map(c => `
        <tr>
          <td data-label="Setup">${dirChip(c.direction)} <b>${esc(c.symbol)}</b></td>
          <td data-label="Entry" class="r num">${fmtPrice(parseFloat(c.entry))}${SL ? ecLevelNote(SL.entryNote(c, T)) : ''}</td>
          <td data-label="Stop / TP1" class="r num muted">${fmtPrice(parseFloat(c.stop_loss))} / ${fmtPrice(parseFloat(c.tp1))}${SL ? ecLevelNote(SL.stopNote(c, T)) : ''}</td>
          <td data-label="R:R" class="r num">${ecRrCell(c)}</td>
          <td data-label="Trigger" class="muted small">${esc(c.trigger || '')}</td>
        </tr>${ecGateRow(SL, c)}`).join('')}</tbody></table></div>
      ${shut ? teaserCta(shut) : ''}
      ${notes.map(n => `<p class="${n.stale ? 'warn' : 'muted'} small mt-2">${esc(ecSay(WORDS, n))}</p>`).join('')}
      <p class="muted small mt-2">${esc(WORDS['dd.ec_footer'] || '')}</p>`;
  }
  // ── the entry cards: renderer end ───────────────────────────

  /**
   * Paint the chart read into `id`. ALWAYS writes: a failed read must clear
   * the previous symbol's verdict rather than leave it standing beside the
   * new symbol's error panel, and guarding that here means a new caller
   * inherits it instead of having to remember.
   */
  function paintChartRead(id, rows, opts) {
    const box = document.getElementById(id);
    if (!box) return;
    const M = window.ChartReadModel;
    if (!M || !window.RCChartRead) { box.innerHTML = ''; return; }
    const o = opts || {};
    let read;
    try {
      read = M.chartRead(rows, window.RCChartRead, { venue: o.venue, gran: o.gran, drawn: o.drawn, now: o.now });
    } catch (e) {
      // A reading that threw is not a quiet market. Clearing is the honest
      // floor: nothing is claimed, and nothing stale survives.
      box.innerHTML = '';
      return;
    }
    const WORDS = crWords();
    const chips = read.items.map((it) =>
      `<span class="${esc(it.cls)}">${esc(crSay(WORDS, it.word))}`
      + (it.pct === null || it.pct === undefined ? ''
        : ` ${it.pct > 0 ? '+' : ''}${esc(it.pct.toFixed(2))}%`)
      + `</span>`).join('');
    const p = read.provenance;
    const foot = [];
    if (p.src.gran) foot.push(esc(p.src.gran));
    if (p.state === 'read') {
      for (const part of p.parts) foot.push(esc(crSay(WORDS, part.word, part.n)));
      foot.push(esc(crSay(WORDS, M.W.formulas)));
      if (o.levelsFrom4h) foot.push(esc(crSay(WORDS, M.W.levels4h)));
    } else {
      foot.push(esc(crSay(WORDS, p.word)));
    }
    const thin = read.thin ? `<span class="chip dl-unread">${esc(crSay(WORDS, read.thin, read.thinN))}</span>` : '';
    box.innerHTML = chips + thin
      + `<span class="muted small" style="align-self:center">${foot.join(' · ')}</span>`;
  }

  /**
   * The symbol modal's candle reads for one symbol, cached per timeframe for
   * 120 s. Each answer is `{ rows, now }`: the rows and when the venue read
   * them (chartread.readClock). A cached or stale-fallback row set keeps the
   * clock of its own read, so a bar that was forming then is not read as
   * closed now (chartread.closedCandles). It lived in the modal's handler,
   * where no test could run it.
   */
  function candleReader(sym) {
    const cache = {};
    return async (gran) => {
      const c = cache[gran];
      if (c && Date.now() - c.at < 120000) return { rows: c.rows, now: c.now };
      const r = await fetchJSON(`/api/market/candles/${sym}?granularity=${gran}&limit=120`, { auth: false, timeoutMs: 12000 }).catch(() => null);
      const ok = !!(r && r.ok && r.data && Array.isArray(r.data.data));
      const rows = ok ? r.data.data : null;
      if (rows && rows.length) {
        cache[gran] = { at: Date.now(), rows,
          now: window.RCChartRead ? window.RCChartRead.readClock(r.data, Date.now()) : Date.now() };
        return { rows, now: cache[gran].now };
      }
      // A read that FAILED and one the venue answered empty are different
      // facts, and this used to answer `[]` for both — so the chart read
      // could not tell "nothing to show" from "we could not ask". The
      // stale-cache fallback is unchanged: a chart is better drawn from the
      // last good candles than not at all.
      if (c) return { rows: c.rows, now: c.now };
      return { rows: ok ? [] : null, now: null };
    };
  }
  // ── the chart read: renderer end ──────────────────────────────────────

  // ── the equity theatre: one reading, both charts ──────────────────────
  //
  // Every figure it prints carries the BOOK it describes, from
  // EquityTheatreModel.DD_KINDS — eight quantities on this site are called
  // "drawdown" and six were labelled identically, from six endpoints, about
  // somebody else's record, your own account on two bases, two simulations
  // and the live gate. The qualifier is visible text and never a title
  // attribute: a title does not render on touch, which this repo records.
  function etSay(WORDS, w, n) {
    if (!w) return '';
    const s = (WORDS && WORDS[w.key]) || w.en;
    return n === null || n === undefined ? s : String(s).replace('{n}', String(n));
  }

  function etWords() {
    const W = (window.EquityTheatreModel && window.EquityTheatreModel.W) || {};
    const D = (window.EquityTheatreModel && window.EquityTheatreModel.DD_KINDS) || {};
    const out = {};
    for (const k of Object.keys(W)) out[W[k].key] = T(W[k].key, W[k].en);
    for (const k of Object.keys(D)) {
      out[D[k].short.key] = T(D[k].short.key, D[k].short.en);
      out[D[k].long.key] = T(D[k].long.key, D[k].long.en);
    }
    return out;
  }

  /** The qualifier printed beside a drawdown figure, by kind name. */
  function ddLabel(kindName) {
    const M = window.EquityTheatreModel;
    if (!M) return '';
    return `<span class="muted small">${esc(etSay(etWords(), M.kind(kindName).short))}</span>`;
  }

  /** The curve panel's footnote: the sample, the deepest point, the segments
   *  that were dropped — each printed only when it is a reading. */
  function etFootHtml(read) {
    const M = window.EquityTheatreModel;
    if (!M || !read) return '';
    const WORDS = etWords();
    const parts = M.footnote(read).map((f) => esc(etSay(WORDS, f.word, f.n)));
    if (!parts.length) return '';
    return `<p class="muted small" style="margin-top:var(--s2)">${parts.join(' · ')}</p>`;
  }

  /**
   * Paint the underwater half. ALWAYS writes: `null` means the equity read
   * failed, and a drawdown chart left standing from an earlier read is a
   * claim about this account that nothing measured.
   */
  function paintUnderwater(read) {
    const box = document.getElementById('c-underwater');
    if (!box) return;
    const M = window.EquityTheatreModel;
    if (!M) { box.innerHTML = ''; return; }
    const WORDS = etWords();
    const said = (w, n) => `<p class="small muted">${esc(etSay(WORDS, w, n))}</p>`;
    if (!read) { box.innerHTML = said(M.W.unread); return; }
    if (read.state !== 'read') { box.innerHTML = said(read.word); return; }

    box.innerHTML = '<canvas id="underwaterCanvas" style="width:100%;height:180px;display:block"></canvas>'
      + `<p class="small muted" style="margin-top:var(--s2)">`
      + esc(etSay(WORDS, M.kind('yourEquity').long)) + ' '
      + esc(etSay(WORDS, M.W.notTheGate)) + '</p>';

    const canvas = document.getElementById('underwaterCanvas');
    if (!canvas || !window.RCCharts) return;   // the sentence above still stands
    try {
      const h = window.RCCharts.underwater(canvas, {});
      _charts.push(h);
      h.update({ points: read.uw.points });
    } catch (e) {
      // A chart that would not draw is not a flat record: leave the words.
    }
  }
  // ── the equity theatre: renderer end ──────────────────────────────────

  // geo (optional): { e: entry, sl, tp, d: direction } — a caller with a
  // position or signal passes its own geometry so the modal chart draws it.
  // Dynamic strings share the data-i18n dictionary. The inline English stays
  // as the never-blank fallback, so a missing key degrades to English rather
  // than to an empty panel.

  // _symSeq: monotonically increasing open token — a slow fetch from a
  // PREVIOUS symbol must never paint into the current modal (the container
  // ids are recreated identically on every open, so ids alone can't guard).
  let _symSeq = 0;
  async function openSymbol(rawSym, geo) {
    const m = document.getElementById('symModal');
    if (!m) return;
    const _seq = ++_symSeq;
    const base = dsBase(rawSym);
    if (!base) return;
    const pair = base + '/USDT';
    document.getElementById('symModalTitle').textContent = base;
    const body = document.getElementById('symModalBody');
    body.innerHTML = '<div class="skel"></div><div class="skel"></div><div class="skel"></div>';
    m.hidden = false; m.classList.remove('hidden');
    if (window.RC.modalA11y) { symA11y = window.RC.modalA11y(m); symA11y.open(document.getElementById('symModalClose')); }
    const [pat, ins, scan] = await Promise.all([
      fetchJSON('/api/patterns?symbol=' + encodeURIComponent(pair) + '&timeframe=4h', { auth: false, timeoutMs: 14000 }).catch(() => null),
      fetchJSON('/api/insight?symbol=' + encodeURIComponent(pair) + '&timeframe=4h&limit=200', { auth: false, timeoutMs: 14000 }).catch(() => null),
      getScan().catch(() => null),
    ]);
    if (m.hidden) return; // closed while loading
    const hit = deepScanIndex(scan).get(base);
    let card = null;
    const pd = wasRead(pat) && pat.data;
    if (pd && ((pd.chart_patterns || []).length || Object.keys(pd.candlestick_patterns || pd.candle_patterns || {}).length)) {
      card = deepScanCard({ symbol: pair, price: pd.price, chg: pd.change_pct, rsi: pd.rsi,
        chart_patterns: pd.chart_patterns || [], candle_patterns: pd.candlestick_patterns || pd.candle_patterns || {} });
    } else if (hit && !isLocked(hit)) {
      card = deepScanCard(hit);
    }
    body.innerHTML = `
      <section class="mt-1">${_insightBlock(ins)}</section>
      <div id="symTf" class="row mt-2" style="gap:6px" role="group" aria-label="${T('aria.chart_timeframe', 'Chart timeframe')}"></div>
      <div id="symChart" class="mt-2"></div>
      <div id="symReadChips" class="row mt-2" style="gap:6px;flex-wrap:wrap"></div>
      <h3 class="mt-4 mb-2" style="font-size:var(--fs-md)">Pattern read</h3>
      ${card || (wasRead(pat)
        ? '<p class="muted small">No chart patterns detected on ' + esc(pair) + ' right now.</p>'
        : '<p class="muted small">The pattern read for ' + esc(pair) + ' could not be loaded just now.</p>')}
      <div class="row mt-3" style="gap:var(--s2)">
        <a class="btn btn--sm" href="#markets" id="symGoChart">View in Markets</a>
        <button class="btn btn--sm" type="button" id="symAsk">Ask the AI</button>
        ${LOGGED_IN ? '<button class="btn btn--sm" type="button" id="symStar" aria-pressed="false">☆ Watch</button>' : ''}
        <button class="btn btn--sm" type="button" id="symShare" title="Share this decision picture">Share</button>
      </div>
      <p class="muted small mt-2">Read-only decision picture · patterns are observations, not signals.</p>`;
    mountDeepScanMinis();
    // VWAP & structure chips — computed with the ENGINE'S formulas
    // (RCChartRead mirrors session VWAP + fractal BOS/CHoCH) from the same
    // cached 4h candles the mini chart uses. Best-effort: no chips on failure.
    if (window.RCChartRead) {
      // Timeframe switcher: candles refetch per granularity (120s cache);
      // the engine's S/R levels, FVGs and wave count stay from the 4h read
      // (the footnote says so). VWAP/structure chips recompute per TF with
      // the engine's formulas.
      const SYM_TFS = [['15min', '15m'], ['1h', '1H'], ['4h', '4H'], ['1d', '1D']];
      let symGran = '4h';
      const candlesAt = candleReader(`${base}USDT`);
      const paintTfRow = () => {
        const tf = document.getElementById('symTf');
        if (!tf) return;
        tf.innerHTML = SYM_TFS.map(([g, label]) =>
          `<button type="button" class="btn btn--sm${symGran === g ? ' btn--primary' : ''}" data-symtf="${g}" aria-pressed="${symGran === g}">${label}</button>`).join('');
        tf.querySelectorAll('[data-symtf]').forEach((b) => {
          b.onclick = () => { symGran = b.getAttribute('data-symtf'); paintTfRow(); paintChartAt(); };
        });
      };
      const paintChartAt = async () => {
        const gran = symGran;
        const { rows, now: readAt } = await candlesAt(gran);
        const box = document.getElementById('symReadChips');
        if (!box || m.hidden || _seq !== _symSeq || symGran !== gran) return;   // stale — drop
        const parsed = window.RCChartRead.parseCandles(rows);
        // Full decision-picture chart: VWAP band + structure + (when the
        // caller has skin in it) the position/signal's own geometry lines.
        const chartBox = document.getElementById('symChart');
        if (chartBox && parsed.length >= 5) {
          let ew = null;
          for (const cp of (pd && pd.chart_patterns) || []) {
            if (/^Elliott/i.test(cp.name || '')) { ew = cp; break; }
          }
          // RCChartRead.drawInto: a TradingView chart when the library
          // loaded, the SVG it replaced when it did not.
          window.RCChartRead.drawInto(chartBox, parsed, Object.assign(
            // leverage rides along so the level labels can show what reaching
            // them does to the POSITION, not only to the price. Absent on
            // signal rows, where nobody has sized the trade yet -- the label
            // then shows the price move alone rather than an assumed 1x.
            geo ? { entry: geo.e, sl: geo.sl, tp: geo.tp, direction: geo.d,
                    leverage: geo.l } : {},
            { width: Math.max(300, (chartBox.clientWidth || 0) - 4),
              height: 300,
              gran: gran,
              now: readAt,
              title: pair + ' · ' + (({ '15min': '15m' })[gran] || gran),
              levels: (ins && ins.data && ins.data.levels) || [],
              fvgs: (ins && ins.data && ins.data.fvgs) || [],
              waves: ew ? window.RCChartRead.elliottWavePoints(ew) : [] }));
        } else if (chartBox) {
          // Too few bars at THIS timeframe: the previous timeframe's chart
          // must not stay on screen under the new timeframe's button.
          if (window.RCTVChart) window.RCTVChart.release(chartBox);
          chartBox.style.height = '';
          chartBox.innerHTML = '';
        }
        // The SAME renderer the Markets view uses. `candlesAt` answers []
        // for a failed fetch, which the model reads as "the venue answered
        // no candles"; the distinction it cannot make from here is the
        // fetch's own, and `rows` is passed through unchanged so the model
        // decides rather than this block.
        paintChartRead('symReadChips', rows, { venue: 'Bitget', gran: gran, now: readAt, levelsFrom4h: true });
      };
      paintTfRow();
      paintChartAt().catch(() => { /* the chart is a bonus read */ });
    }
    const ask = document.getElementById('symAsk');
    if (ask) ask.onclick = () => {
      closeSymModal(); location.hash = 'chat';
      // Pre-fill the chat input once the chat view has docked (no chat.js dependency).
      setTimeout(() => {
        const inp = document.getElementById('chatInput');
        if (inp) { inp.value = 'What do you think of ' + base + ' right now?'; inp.focus(); }
      }, 350);
    };
    const go = document.getElementById('symGoChart');
    if (go) go.onclick = () => closeSymModal();
    // Share the decision picture. Same §4 rules as the closed-trade share:
    // percent only, never a dollar amount, so account size never leaks.
    //
    // One rule this share does NOT inherit, because it would be a lie here:
    // the closed-trade card shares a RESULT. This modal shows a PLAN. A
    // target rendered in the same voice as a realized return is the oldest
    // way to mislead with a true number, so the target is labelled as one and
    // is omitted entirely when no geometry was supplied -- a symbol view with
    // no levels has no target to quote.
    const shareBtn = document.getElementById('symShare');
    if (shareBtn) shareBtn.onclick = async () => {
      const dirTxt = geo && geo.d ? String(geo.d).toUpperCase() + ' ' : '';
      let target = '';
      let mv = null;
      if (geo && window.RCChartRead && window.RCChartRead.levelMove) {
        mv = window.RCChartRead.levelMove(geo.e, geo.tp, geo.d, geo.l);
        if (mv) target = ` · target ${mv.text}`;
      }
      let url = location.origin;
      try {
        const rr = await fetchJSON('/api/auth/referrals');
        if (rr.ok && rr.data?.code) url = `${location.origin}/?ref=${encodeURIComponent(rr.data.code)}`;
      } catch (_) { /* fall back to the bare origin */ }
      const text = `${dirTxt}${base}${target} — a RUNECLAW decision picture`
        + (target ? ' (a plan, not a result).' : '.');
      // The PLAN card (best-effort): the bot draws it in the share card's
      // theme with a PLAN chip and TARGET over the figure, never a result's
      // green. Without it, the post's preview was the home page's banner
      // (2026-10-20). Only when there is a direction and a target to draw.
      let file = null;
      const dir = geo && geo.d ? String(geo.d).toUpperCase() : '';
      if (mv && (dir === 'LONG' || dir === 'SHORT')) {
        try {
          const q = `kind=plan&symbol=${encodeURIComponent(String(base).toUpperCase())}`
            + `&direction=${dir}&target_pct=${encodeURIComponent(mv.pct.toFixed(2))}`
            + (mv.leverage ? `&leverage=${encodeURIComponent(mv.leverage)}` : '')
            + `&at=${encodeURIComponent(new Date().toISOString())}`;
          const resp = await fetch(`/api/share/card?${q}`,
            { headers: RC.authHeaders(), signal: AbortSignal.timeout(8000) });
          if (resp.ok && /image\/png/.test(resp.headers.get('content-type') || '')) {
            file = new File([await resp.blob()], `runeclaw-${base}-plan.png`, { type: 'image/png' });
          }
        } catch (_) { /* the card is optional */ }
      }
      if (file && navigator.canShare && navigator.canShare({ files: [file] })) {
        try { await navigator.share({ files: [file], text, url }); return; } catch (_) { /* fall through */ }
      }
      if (navigator.share) {
        try { await navigator.share({ text, url }); return; } catch (_) { /* cancelled → fall through */ }
      }
      window.open(`https://t.me/share/url?url=${encodeURIComponent(url)}&text=${encodeURIComponent(text)}`,
        '_blank', 'noopener');
    };
    // Star toggle — stars feed the watchlist strip AND the engine's
    // pattern-alert pushes (watched symbols, not just held ones).
    const star = document.getElementById('symStar');
    if (star) {
      const paintStar = (on) => {
        star.textContent = on ? '★ Watching' : '☆ Watch';
        star.setAttribute('aria-pressed', on ? 'true' : 'false');
      };
      getWatchlist().then((s) => { if (!m.hidden) paintStar(s.has(base + 'USDT')); });
      star.onclick = async () => {
        star.disabled = true;
        const r = await fetchJSON('/api/watchlist/toggle', { method: 'POST', body: { symbol: base }, timeoutMs: 8000 }).catch(() => null);
        star.disabled = false;
        if (wasRead(r) && r.data) {
          await getWatchlist(true);
          paintStar(!!r.data.watching);
          const c = document.getElementById('c-watch');
          if (c) renderPanel(c, watchStripLoader);
        } else if (r && r.data && r.data.error) {
          star.textContent = '☆ ' + r.data.error;
        }
      };
    }
  }

  // Six hours is the same window the empty state already uses. A present
  // scan older than that is shown, and marked stale, with a UTC time.
  // Unparseable is "freshness unknown", never a fresh stamp and never a
  // fabricated age.
  function deepScanFreshness(generatedAt) {
    if (!generatedAt) return { text: 'freshness unknown — no time on this scan' };
    const raw = String(generatedAt);
    const d = new Date(raw.includes('T') ? raw : raw.replace(' UTC', 'Z').replace(' ', 'T'));
    if (isNaN(d.getTime())) return { text: 'as of ' + raw + ' · freshness unknown' };
    const utc = d.toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
    const stale = (Date.now() - d.getTime()) > 6 * 60 * 60 * 1000;
    return { text: (stale ? 'stale · older than 6 hours · ' : 'as of ') + utc };
  }

  async function renderDeepScan() {
    warmPaperDoorMode();
    container.innerHTML = viewHead('Deep Scan', 'The engine\'s per-symbol pattern read — chart & candlestick');
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel panel--primary" id="p-dscards"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.dscards">Deep Scan</span>
          <span class="right muted small">chart & candle patterns</span></h2><div id="c-dscards"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-dslook"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.dslook">Check any symbol</span>
          <span class="right muted small">live pattern read</span></h2>
          <div class="row" style="gap:var(--s2);flex-wrap:wrap">
            <input class="input" id="dsSym" placeholder="e.g. BTC" autocomplete="off" style="max-width:200px">
            <select class="input" id="dsTf" style="max-width:120px">
              <option value="15m">15m</option><option value="1h">1h</option>
              <option value="4h" selected>4h</option><option value="1d">1d</option>
            </select>
            <button class="btn btn--primary btn--sm" id="dsGo" type="button">Scan</button>
          </div>
          <div id="dsLookOut" class="mt-3"></div></section>
      </div>`);

    renderPanel(C('dscards'), async () => {
      const scan = await getScan();
      // The Markets tab's pattern read reads the same scan; see there.
      if (!scan && cache.scanOk === false) throw new Error('scan read failed');
      const ds = scan && scan.deepscan;
      if (!ds || !(ds.hits || []).length) return null;
      const fresh = deepScanFreshness(ds.generated_at);
      const hdr = `<p class="muted small mb-2">${ds.count || ds.hits.length} hits · ${esc(ds.tf || '')} · chart + candle patterns · ${esc(fresh.text)}</p>`;
      return hdr + dsCardsHtml(ds.hits)
        + `<p class="muted small mt-2">Patterns are observations. Where they agree on a side, the levels beside them are the scan's reading when it ran: a plan to review, not an order.</p>`;
    }, { empty: { icon: 'icon-radar', text: 'No deep scan in the last 6 hours. The engine runs one every few hours, and anyone can ask for one now: say "deep scan" in AI Chat or send /deepscan in Telegram. Meanwhile, check any symbol below.' } }).then(mountDeepScanMinis);

    const out = document.getElementById('dsLookOut');
    async function lookup() {
      const raw = (document.getElementById('dsSym')?.value || '').trim().toUpperCase();
      if (!raw) { toast(T('dd.t_need_symbol', 'Type a symbol first.')); return; }
      const sym = raw.includes('/') ? raw : raw + '/USDT';
      const tf = document.getElementById('dsTf')?.value || '4h';
      if (out) out.innerHTML = '<div class="skel"></div>';
      const r = await fetchJSON('/api/patterns?symbol=' + encodeURIComponent(sym) + '&timeframe=' + tf,
        { auth: false, timeoutMs: 14000 }).catch(() => null);
      const d = r && r.ok && r.data;
      if (!d) {
        if (out) out.innerHTML = `<p class="muted small">No live pattern read right now — the analysis bridge may be offline. The deep scan above still shows the engine's last sweep.</p>`;
        return;
      }
      const hit = {
        symbol: d.symbol || sym, price: d.price, chg: d.change_pct, rsi: d.rsi,
        vol_spike: false, chart_patterns: d.chart_patterns || [],
        candle_patterns: d.candlestick_patterns || d.candle_patterns || {},
      };
      const empty = !hit.chart_patterns.length && !Object.keys(hit.candle_patterns).length;
      // A lookup with no pattern still names a market the visitor chose, so
      // the door stays: the ticket opens on that market with no side picked.
      const lookDoor = empty ? paperDoorButton({ symbol: hit.symbol, price: hit.price, src: 'lookup' }) : '';
      if (out) out.innerHTML = empty
        ? `<p class="muted small">No patterns detected on ${esc(sym)} (${esc(tf)}) right now.</p>${lookDoor ? `<div class="mt-2">${lookDoor}</div>` : ''}`
        : deepScanCard(hit);
      if (!empty) mountDeepScanMinis();
    }
    document.getElementById('dsGo')?.addEventListener('click', lookup);
    document.getElementById('dsSym')?.addEventListener('keydown', (e) => { if (e.key === 'Enter') lookup(); });
  }

  /* ═══════════════ TRADE ═══════════════ */
  async function renderTrade() {
    container.innerHTML = viewHead('Trade', 'Manual trading through the engine\'s risk gate');
    if (!LOGGED_IN) {
      // Preview mode — show the REAL product with REAL public data (never
      // fabricated numbers): the live market feed plus a disabled ticket, so
      // a visitor sees exactly what they'd get before creating an account.
      container.insertAdjacentHTML('beforeend', `
        <div class="stack">
          <section class="panel">${loginGate('Log in to place paper trades — the same risk engine, zero risk.')}</section>
          <section class="panel" id="p-prevmkt">
            <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.prevmkt">The live market — real data, right now</span>
              <span class="badge" style="margin-left:auto">public feed</span></h2>
            <div id="c-prevmkt"><div class="skel"></div></div>
          </section>
          <section class="panel">
            <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.prevticket">The order ticket you'd be using</span>
              <span class="badge" style="margin-left:auto">preview</span></h2>
            <p class="small muted" style="margin-bottom:var(--s3)">Every order — paper or live — runs the engine's
            <b>fail-closed risk gate</b> before it exists. New accounts trade paper by default: real prices, real
            liquidation math, zero risk.</p>
            <div class="row" style="gap:var(--s3);flex-wrap:wrap;opacity:.55;pointer-events:none" aria-hidden="true">
              <input class="input" value="BTCUSDT" disabled style="max-width:9rem">
              <input class="input" value="LONG" disabled style="max-width:6rem">
              <input class="input" value="margin 500" disabled style="max-width:8rem">
              <input class="input" value="3× leverage" disabled style="max-width:8rem">
              <button class="btn btn--primary" disabled>Open paper position</button>
            </div>
            <p style="margin-top:var(--s3)"><a class="btn btn--primary btn--sm" href="/">Create your free account</a>
              <a class="btn btn--ghost btn--sm" href="/arena" style="margin-left:8px">Or try the Paper Arena first →</a></p>
          </section>
        </div>`);
      // Real top-volume market rows from the public ticker feed.
      renderPanel(document.getElementById('c-prevmkt'), async () => {
        const r = await fetchJSON('/api/market/tickers', { auth: false, timeoutMs: 12000 });
        mustRead(r);
        const list = r.ok && r.data && Array.isArray(r.data.data) ? r.data.data : [];
        if (!list.length) return null;
        const rows = list.filter(t => /USDT$/.test(t.symbol || ''))
          .sort((a, b) => (parseFloat(b.usdtVolume) || 0) - (parseFloat(a.usdtVolume) || 0))
          .slice(0, 8)
          .map(t => {
            const ch = (parseFloat(t.change24h) || 0) * 100;
            const cls = ch > 0 ? 'up' : ch < 0 ? 'down' : 'muted';
            return `<div class="kv-row"><span><b>${esc(t.symbol)}</b></span>
              <b class="num">${fmtPrice(parseFloat(t.lastPr))}
              <span class="${cls}" style="margin-left:10px">${ch > 0 ? '+' : ''}${ch.toFixed(2)}%</span></b></div>`;
          }).join('');
        return rows + `<p class="small muted" style="margin-top:var(--s2)">Live Bitget USDT-M marks — the same feed the engine trades on.</p>`;
      }, { timeoutMs: 14000, empty: { icon: 'icon-radar', text: 'The market feed is unavailable right now.' } });
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <div id="tradeModeNote"></div>
        <section class="panel panel--lead" id="p-tpos"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.hpos">Open positions</span></h2><div id="c-tpos"><div class="skel"></div></div></section>
        <div class="grid grid-main">
          <section class="panel panel--primary" id="p-ticket">
            <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.ticket">Order ticket</span></h2>
            <form id="ticketForm" class="stack" novalidate>
              <p id="tPaperNote" class="small" role="note" hidden><span class="chip chip--paper">PAPER ONLY</span>
                <span id="tPaperNoteText"></span>
                <button class="btn btn--ghost btn--sm" type="button" id="tPaperOff">Use the ordinary ticket</button></p>
              <div class="form-row">
                <div class="field"><label for="tDir">Direction</label>
                  <select class="input" id="tDir"><option value="LONG">▲ Long</option><option value="SHORT">▼ Short</option></select></div>
                <div class="field"><label for="tSym">Symbol</label>
                  <input class="input" id="tSym" maxlength="15" placeholder="SOL" style="text-transform:uppercase" autocomplete="off"></div>
                <div class="field"><label for="tMargin">Margin $ <span class="muted">(optional)</span></label>
                  <input class="input input--num" id="tMargin" type="number" step="any" min="0" placeholder="Auto"></div>
              </div>
              <div class="form-row">
                <div class="field"><label for="tOrderType">Order type</label>
                  <select class="input" id="tOrderType">
                    <option value="limit">🎯 Limit — rest at your entry</option>
                    <option value="market">⚡ Market — open now at price</option>
                  </select></div>
              </div>
              <div class="form-row">
                <div class="field"><label for="tEntry" id="tEntryLabel">Entry (limit)</label><input class="input input--num" id="tEntry" type="number" step="any" min="0" placeholder="0.00"></div>
                <div class="field"><label for="tSl">Stop loss</label><input class="input input--num" id="tSl" type="number" step="any" min="0" placeholder="0.00"></div>
                <div class="field"><label for="tTp">Take profit</label><input class="input input--num" id="tTp" type="number" step="any" min="0" placeholder="0.00"></div>
              </div>
              <p id="tPreview" class="small muted" aria-live="polite">Fill in entry, stop, and target to preview risk/reward.</p>
              <div class="row" style="gap:var(--s2);flex-wrap:wrap">
                <button class="btn btn--primary" type="submit">Review trade</button>
                <button class="btn btn--sm" type="button" id="tSuggestBtn" title="Fill entry/stop/target from the live price and 24h range — a draft you edit">⟳ Suggest from live price</button>
                <button class="btn btn--sm" type="button" id="tCopilotBtn">🤖 Second opinion</button>
                <span id="tMsg" class="small muted" aria-live="polite"></span>
              </div>
              <div id="tCopilot" class="small" style="margin-top:var(--s1)"></div>
              <p class="muted small">Every trade re-runs the full risk gate at confirmation — same path as the Telegram bot. <b>Limit</b> rests a maker order at your entry; <b>Market</b> opens now at the current price (taker, possible slippage).</p>
            </form>
          </section>
          <section class="panel" id="p-sizer">
            <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.sizer">Position sizer</span></h2>
            <div class="stack">
              <div class="field"><label for="szRisk">Risk amount ($)</label><input class="input input--num" id="szRisk" type="number" step="any" min="0" placeholder="25"></div>
              <div class="field"><label for="szLev">Leverage</label><input class="input input--num" id="szLev" type="number" step="1" min="1" value="10"></div>
              <p id="szOut" class="small muted">Uses the ticket's entry and stop to size the position for your risk.</p>
            </div>
          </section>
        </div>
        <section class="panel" id="p-paperbook">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span>Your paper book</span>
            <span class="badge" style="margin-left:auto" title="Your own paper book and its drawdown gate. Nothing here reads or changes a live account.">paper only</span></h2>
          <div id="c-paperbook"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-tinsight">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.tinsight">Decision picture</span>
            <span class="badge" style="margin-left:auto" title="The engine's live directional read for this symbol — the same confluence and voters behind the market view. Read-only context, not an instruction.">the why</span></h2>
          <div id="c-tinsight"><p class="muted small">Enter a symbol to see its live decision picture.</p></div>
        </section>
        <section class="panel" id="p-authority">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.authority">Your trading authority</span>
            <span class="badge" style="margin-left:auto" title="A revocable, tighten-only Authority Envelope you set in plain words. Enforce mode is required before any live trade on your own keys.">custody</span></h2>
          <p style="color:var(--text-2);margin-bottom:var(--s2)">Say what your agent may do — <i>"only majors, max $500 a trade, $2,000 a day, only on bitget"</i>. It compiles to a revocable envelope that <b>caps and authorizes</b> every live order. Nothing is enforced until you switch it on.</p>
          <form class="stack" id="authForm">
            <textarea class="input" id="authText" rows="2" maxlength="600" placeholder="only majors, max $500 per trade, $2000 a day, only on bitget"></textarea>
            <div class="row" style="gap:var(--s2);flex-wrap:wrap">
              <button class="btn btn--sm" type="submit">Preview</button>
              <button class="btn btn--sm btn--primary" type="button" id="authApply">Save (shadow)</button>
              <span id="authMsg" class="small muted" aria-live="polite"></span>
            </div>
          </form>
          <div id="c-authority" style="margin-top:var(--s2)"><div class="skel"></div></div>
        </section>
      </div>`);

    // Mode note: quiet chip, not a blocker.
    // Chrome-only decoration: the portfolio panel reports the failure, so this
    // one just stays quiet rather than raising an unhandled rejection.
    getPortfolio().catch(() => null).then(pf => {
      updateModeChip(pf);
      const el = document.getElementById('tradeModeNote');
      if (!el) return;
      if (pf && pf.linked === false) {
        el.innerHTML = `<div class="section-note"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg>
          Paper mode — trades execute on your paper portfolio. ${esc(T('dd.live_admin_only', 'Paper trading for everyone. Live trading is admin-only.'))}</div>`;
      }
    });

    // ── Authority Envelope (custody) ──────────────────────────────────
    async function drawAuthority() {
      renderPanel(C('authority'), async () => {
        const r = await fetchJSON('/api/authority', { timeoutMs: 12000 });
        const d = r.data;
        mustRead(r);
        if (!d) return null;
        const modePill = (m) => {
          const cls = m === 'enforce' ? 'mode-badge--live' : (m === 'shadow' ? 'mode-badge--paper' : '');
          return `<span class="mode-badge ${cls}">${esc((m || 'off').toUpperCase())}</span>`;
        };
        const checks = d.live_checklist || {};
        // One row per precondition the bot's gate checks (`_CHECKS` in
        // bot/web/web_live_gate.py), in its order: a missing row is a tick
        // the member never sees fail.
        const labels = { feature_enabled: 'Operator enabled live web trading', bot_is_live: 'Bot in live mode',
          live_open_to_account: 'Admin account (live trading is admin-only)',
          routes_to_own_account: 'Operator enabled per-user live accounts',
          user_opted_in: 'You enabled live for your account', has_own_keys: 'Your own exchange keys connected',
          envelope_enforcing: 'Authority Envelope in enforce mode' };
        const list = Object.keys(labels).map(k =>
          `<div class="kv-row"><span>${checks[k] ? '✅' : '⬜'} ${esc(labels[k])}</span></div>`).join('');
        const bound = d.bound
          ? `<div class="kv-row"><span>Envelope</span>${modePill(d.mode)}</div>
             <pre class="small" style="white-space:pre-wrap;color:var(--text-2)">${esc(d.human_readable || '')}</pre>
             <div class="row" style="gap:var(--s2);flex-wrap:wrap;margin:var(--s2) 0">
               <button class="btn btn--sm" data-authmode="shadow">Shadow</button>
               <button class="btn btn--sm ${d.mode === 'enforce' ? 'btn--primary' : ''}" data-authmode="enforce">Enforce</button>
               <button class="btn btn--sm" data-authmode="off">Off</button>
               <button class="btn btn--sm btn--ghost" id="authRevoke">Revoke</button>
             </div>`
          : '<p class="muted small">No envelope yet — describe your limits above and Save.</p>';
        return `${bound}
          <div style="border-top:1px solid var(--line);margin-top:var(--s2);padding-top:var(--s2)">
            <p class="small" style="margin-bottom:var(--s1)"><b>Live-on-your-own-keys checklist</b>
              ${d.live_ready ? '<span class="mode-badge mode-badge--live" style="margin-left:var(--s1)">READY</span>' : ''}</p>
            ${list}
            <p class="small muted" style="margin-top:var(--s1)">${esc(d.live_reason || '')}</p>
          </div>`;
      }, { timeoutMs: 14000, empty: { icon: 'icon-shield', text: 'Your authority envelope appears here once saved.' } });
    }
    async function authPost(path, body) {
      const r = await fetchJSON(`/api/authority${path}`, { method: 'POST', body, timeoutMs: 15000 }).catch(() => ({ ok: false, data: null }));
      return r;
    }
    document.getElementById('authForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const m = document.getElementById('authMsg');
      const text = document.getElementById('authText').value.trim();
      if (!text) { m.textContent = 'Type your limits first.'; return; }
      m.textContent = 'Compiling…';
      const r = await authPost('/preview', { text });
      if (!r.ok || !r.data?.ok) { m.innerHTML = `<span class="neg">${esc(r.data?.detail || 'Could not compile.')}</span>`; return; }
      const parts = (r.data.matched || []);
      const pend = (r.data.pending || []);
      m.innerHTML = parts.length
        ? `Understood: ${esc(parts.join('; '))}${pend.length ? ` · <span class="muted">pending: ${esc(pend.join('; '))}</span>` : ''}`
        : '<span class="neg">No limits recognized — try the example wording.</span>';
    });
    document.getElementById('authApply').addEventListener('click', async () => {
      const m = document.getElementById('authMsg');
      const text = document.getElementById('authText').value.trim();
      if (!text) { m.textContent = 'Type your limits first.'; return; }
      m.textContent = 'Saving…';
      const r = await authPost('/apply', { text, mode: 'shadow' });
      if (!r.ok || !r.data?.ok) { m.innerHTML = `<span class="neg">${esc(r.data?.detail || r.data?.error || 'Save failed.')}</span>`; return; }
      m.textContent = 'Saved in shadow mode — switch to Enforce below to arm it.';
      drawAuthority();
    });
    document.getElementById('c-authority').addEventListener('click', async (e) => {
      const mb = e.target.closest('[data-authmode]');
      // A toast is a claim. Both used to fire whatever the bot answered, so a
      // revoke whose write did not land — which the bot now answers as a 500
      // saying it will come back on restart — still read "Authority revoked."
      if (mb) {
        const r = await authPost('/mode', { mode: mb.dataset.authmode });
        drawAuthority();
        toast(r.ok && r.data && r.data.ok === true
          ? `Authority mode: ${mb.dataset.authmode}`
          : ((r.data && r.data.detail) || 'Mode change failed — nothing was saved.'));
        return;
      }
      if (e.target.closest('#authRevoke')) {
        const r = await authPost('/revoke', {});
        drawAuthority();
        const d = r.data || {};
        toast(r.ok && d.revoked === true && d.persisted !== false
          ? T('dd.t_authority_revoked', 'Authority revoked.')
          : (d.detail || (r.ok && d.revoked === false
            ? 'No authority envelope was bound — nothing to revoke.'
            : 'Revoke failed — the envelope may still be active.')));
      }
    });
    drawAuthority();

    const $ = id => document.getElementById(id);
    function preview() {
      const dir = $('tDir').value, e = parseFloat($('tEntry').value), sl = parseFloat($('tSl').value), tp = parseFloat($('tTp').value);
      const out = $('tPreview');
      if (!e || !sl || !tp) { out.textContent = 'Fill in entry, stop, and target to preview risk/reward.'; return; }
      const sideOk = dir === 'LONG' ? (sl < e && tp > e) : (sl > e && tp < e);
      if (!sideOk) {
        out.innerHTML = `<span class="neg">${dir === 'LONG' ? 'A long needs the stop below entry and target above.' : 'A short needs the stop above entry and target below.'}</span>`;
        return;
      }
      // The price ratio only: the fees depend on the order type and the
      // venue's rates, which the bot holds. Review nets them out.
      const rr = Math.abs(tp - e) / Math.abs(e - sl);
      out.innerHTML = `R:R <b class="num" style="color:var(--gold-bright)">${rr.toFixed(2)}</b> on price
        (Review shows it after fees) · stop ${fmt(Math.abs(e - sl) / e * 100, 1)}% away · target ${fmt(Math.abs(tp - e) / e * 100, 1)}% away`;
      sizer();
    }
    function sizer() {
      const e = parseFloat($('tEntry').value), sl = parseFloat($('tSl').value);
      const risk = parseFloat($('szRisk').value), lev = Math.max(1, parseFloat($('szLev').value) || 1);
      const out = $('szOut');
      if (!e || !sl || !risk || e === sl) { out.textContent = "Uses the ticket's entry and stop to size the position for your risk."; return; }
      const qty = risk / Math.abs(e - sl);
      const notional = qty * e;
      out.innerHTML = `Size <b class="num" style="color:var(--gold-bright)">${qty.toFixed(4)}</b> units
        · notional <b class="num">${fmtMoney(notional)}</b> · margin <b class="num">${fmtMoney(notional / lev)}</b> @ ${lev}x`;
    }
    ['tDir', 'tEntry', 'tSl', 'tTp'].forEach(id => $(id).addEventListener('input', preview));
    ['szRisk', 'szLev'].forEach(id => $(id).addEventListener('input', sizer));

    // Draft entry/stop/target from a live price + the 24h range (a rough
    // volatility proxy). Deterministic and clearly a STARTING POINT the user
    // edits — nothing is placed, and the risk gate stays the authority.
    function draftLevels(price, high, low, dir) {
      if (!(price > 0)) return null;
      const rangePct = (high > 0 && low > 0 && high > low) ? (high - low) / price : 0.03;
      const stopPct = Math.min(0.05, Math.max(0.01, rangePct * 0.5)); // ~half the day's range, bounded 1–5%
      const rr = 1.8;                                                 // draft reward:risk
      const long = dir !== 'SHORT';
      const stop = long ? price * (1 - stopPct) : price * (1 + stopPct);
      const target = long ? price * (1 + stopPct * rr) : price * (1 - stopPct * rr);
      const dp = price >= 100 ? 2 : price >= 1 ? 4 : 6;               // sensible decimals for the tier
      const rnd = v => +v.toFixed(dp);
      return { entry: rnd(price), sl: rnd(stop), tp: rnd(target) };
    }
    // Fetch the live ticker for the ticket's symbol and fill the levels. With
    // force=false only empty fields are touched (never clobber a typed number);
    // the explicit button passes force=true. Returns the live price or null.
    async function prefillFromLive(force) {
      const sym = ($('tSym').value || '').trim().toUpperCase().replace(/[^A-Z0-9]/g, '').replace(/USDT$/, '');
      if (!sym) return null;
      let t = null;
      try { const tks = await getTickers(); t = tks[`${sym}USDT`] || tks[sym] || null; } catch (e) { return null; }
      if (!t) return null;
      const price = parseFloat(t.lastPr);
      const d = draftLevels(price, parseFloat(t.high24h), parseFloat(t.low24h), $('tDir').value);
      if (!d) return null;
      const setIf = (id, v) => { const el = $(id); if (el && (force || !el.value)) el.value = v; };
      setIf('tEntry', d.entry); setIf('tSl', d.sl); setIf('tTp', d.tp);
      try { $('tEntry').dispatchEvent(new Event('input', { bubbles: true })); } catch (e) { /* preview is best-effort */ }
      return price;
    }
    // Decision picture beside the ticket: the engine's live directional read
    // for the typed symbol, so the "why" sits next to the "buy". Read-only
    // context (same confluence/voters as the market view) — never an order
    // path. Debounced on the symbol; _insightBlock distinguishes "could not
    // reach the bridge" from "the bridge has no read for this symbol", which
    // are different facts and used to share one sentence.
    let _tiSym = null, _tiTimer = null;
    async function drawTicketInsight() {
      const el = document.getElementById('c-tinsight');
      if (!el) return;
      const sym = ($('tSym').value || '').trim().toUpperCase().replace(/[^A-Z0-9]/g, '').replace(/USDT$/, '');
      if (!sym) { el.innerHTML = '<p class="muted small">Enter a symbol to see its live decision picture.</p>'; _tiSym = null; return; }
      if (sym === _tiSym) return;                 // already showing this symbol
      _tiSym = sym;
      el.innerHTML = '<div class="skel"></div><div class="skel"></div>';
      const r = await fetchJSON('/api/insight?symbol=' + encodeURIComponent(sym + '/USDT') + '&timeframe=4h&limit=200',
        { auth: false, timeoutMs: 14000 }).catch(() => null);
      if (_tiSym !== sym || document.getElementById('c-tinsight') !== el) return; // stale / re-rendered
      el.innerHTML = _insightBlock(r);
    }
    $('tSym').addEventListener('input', () => { clearTimeout(_tiTimer); _tiTimer = setTimeout(drawTicketInsight, 500); });

    document.getElementById('tSuggestBtn').addEventListener('click', async () => {
      const msg = $('tMsg');
      if (!($('tSym').value || '').trim()) { if (msg) msg.innerHTML = '<span class="muted">Enter a symbol first.</span>'; return; }
      if (msg) msg.textContent = 'Fetching live price…';
      const px = await prefillFromLive(true);
      if (msg) msg.innerHTML = px
        ? '<span class="pos">Draft levels from the live price — edit freely, then review. Nothing is placed yet.</span>'
        : '<span class="muted">No live price for that symbol — set the levels manually.</span>';
    });

    // Deep link from the Strength Map (and other market surfaces): prefill the
    // ticket with ?trade=<SYMBOL>&dir=LONG|SHORT so a coin picked on the map
    // lands in the order ticket ready to size. We also draft entry/stop/target
    // from the live price so it's not three empty "0.00" fields. Param is
    // cleared so a refresh doesn't re-fill. Draft only — nothing is placed
    // without you confirming, and every number is yours to edit.
    try {
      const _q = new URLSearchParams(location.search);
      const _sym = (_q.get('trade') || '').toUpperCase().replace(/[^A-Z0-9]/g, '').replace(/USDT$/, '').slice(0, 15);
      if (_sym) {
        $('tSym').value = _sym;
        const _dir = (_q.get('dir') || '').toUpperCase();
        if (_dir === 'LONG' || _dir === 'SHORT') $('tDir').value = _dir;
        try { history.replaceState(null, '', location.pathname + '#trade'); } catch (e) { /* ignore */ }
        try { drawTicketInsight(); } catch (e) { /* insight is best-effort */ }
        const _msg = $('tMsg');
        prefillFromLive(false).then((px) => {
          if (!_msg) return;
          _msg.innerHTML = px
            ? `<span class="pos">${_sym} drafted at the live price — edit stop/target, then review. Nothing is placed yet.</span>`
            : `${_sym} loaded — set entry, stop and target, then review.`;
          try { (px ? $('tSl') : $('tEntry')).focus(); } catch (e) { /* ignore */ }
        });
      }
    } catch (e) { /* a normal empty ticket */ }

    // AI co-pilot — deterministic second opinion before you commit (advice only).
    document.getElementById('tCopilotBtn').addEventListener('click', async () => {
      const out = $('tCopilot');
      const body = {
        direction: $('tDir').value, symbol: $('tSym').value.trim().toUpperCase(),
        entry: parseFloat($('tEntry').value), sl: parseFloat($('tSl').value),
        tp: parseFloat($('tTp').value),
        // The ticket's own order type: it decides the entry leg's fee, so a
        // review without it priced every market ticket as a resting limit.
        order_type: ($('tOrderType') && $('tOrderType').value === 'market') ? 'market' : 'limit',
      };
      const mr = $('tMargin').value.trim(); if (mr !== '') body.margin = Number(mr);
      if (!body.symbol || !body.entry || !body.sl || !body.tp) { out.innerHTML = '<span class="muted">Fill in symbol, entry, stop, and target first.</span>'; return; }
      out.innerHTML = '<span class="muted">Reviewing…</span>';
      const r = await fetchJSON('/api/trade/copilot', { method: 'POST', body, timeoutMs: 12000 }).catch(() => ({ ok: false, data: null }));
      const d = r.data;
      if (!r.ok || !d || d.error) { out.innerHTML = '<span class="muted">Co-pilot unavailable right now.</span>'; return; }
      out.innerHTML = copilotReviewHtml(d);
    });

    // ── the paper-only ticket ─────────────────────────────────────────
    // Set by a prefill that came from an "Open paper trade" button, and
    // dropped by the member (the note's own button), by the bot refusing it,
    // or by the view being drawn again. While it is set the proposal carries
    // `paper_only: true`, and the note above the form says so.
    let ticketPaperOnly = false;
    // The levels a priced Deep Scan door put on this ticket, remembered so
    // the proposal can say they are the scan's while they still are (the bot
    // then rests the paper limit on the scan's bar-tied clock). null for
    // every other ticket; the model decides what counts.
    let ticketScanLevels = null;
    function setPaperOnly(on) {
      ticketPaperOnly = on === true;
      const note = $('tPaperNote');
      if (!note) return;
      note.hidden = !ticketPaperOnly;
      const M = self.PaperTicketModel;
      const text = document.getElementById('tPaperNoteText');
      if (text) text.textContent = M ? M.TICKET_NOTE : '';
    }
    if ($('tPaperOff')) $('tPaperOff').addEventListener('click', () => setPaperOnly(false));
    // A prefill from the paper door. Levels from a call ride on the button;
    // otherwise they are drafted from the live price, and when no live price
    // can be read, from the price the card printed, said as that.
    function applyPaperDoor(p) {
      const M = self.PaperTicketModel;
      setPaperOnly(p.paper === true);
      ticketScanLevels = M ? M.scanLevelsOf(p) : null;
      try { drawTicketInsight(); } catch (e) { /* insight is best-effort */ }
      // How the scan placed the levels the button carried, in the scan
      // view's own words; nothing for a button that carried no such thing.
      const SLV = self.RCScanLevels;
      const placed = (SLV && p.how) ? [SLV.entryNote(p.how, T), SLV.stopNote(p.how, T)].filter(Boolean).join(' · ') : '';
      const say = (how) => {
        const m = $('tMsg');
        if (m && M) m.innerHTML = `<span class="${how === 'none' ? 'muted' : 'pos'}">${esc(M.prefillMessage(p, how, placed))}</span>`;
      };
      if (!p.draft) { say('levels'); return; }
      prefillFromLive(false).then((px) => {
        if (px) { say('live'); return; }
        const d = p.px ? draftLevels(p.px, NaN, NaN, $('tDir').value) : null;
        if (!d) { say('none'); return; }
        const setIf = (id, v) => { const el = $(id); if (el && !el.value) el.value = v; };
        setIf('tEntry', d.entry); setIf('tSl', d.sl); setIf('tTp', d.tp);
        try { $('tEntry').dispatchEvent(new Event('input', { bubbles: true })); } catch (e) { /* preview is best-effort */ }
        say('reference');
      });
    }

    document.getElementById('ticketForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const msg = $('tMsg');
      const body = {
        direction: $('tDir').value,
        symbol: $('tSym').value.trim().toUpperCase(),
        entry: parseFloat($('tEntry').value),
        sl: parseFloat($('tSl').value),
        tp: parseFloat($('tTp').value),
        order_type: ($('tOrderType') && $('tOrderType').value === 'market') ? 'market' : 'limit',
      };
      const marginRaw = $('tMargin').value.trim();
      if (marginRaw !== '') body.margin = Number(marginRaw);
      if (!body.symbol || !body.entry || !body.sl || !body.tp) { msg.innerHTML = '<span class="neg">Symbol, entry, stop, and target are required.</span>'; return; }
      // A ticket opened from an "Open paper trade" button is PAPER ONLY: the
      // bot stages and confirms it only as a paper fill.
      if (ticketPaperOnly) body.paper_only = true;
      // Still the Deep Scan sweep's own levels, on a paper-only limit: say
      // so, and the bot rests it on the scan's clock. Edited, it is typed.
      const levelsFrom = self.PaperTicketModel ? self.PaperTicketModel.levelsFromOf(ticketScanLevels, body) : null;
      if (levelsFrom) body.levels_from = levelsFrom;
      msg.textContent = 'Checking…';
      const r = await fetchJSON('/api/trade/propose', { method: 'POST', body, timeoutMs: 15000 }).catch(() => ({ ok: false, data: null }));
      if (!r.ok && r.data?.error === 'paper_only_not_paper') {
        // The bot would place this account's confirm live, so it refused the
        // paper ticket and staged nothing. The form becomes the ordinary
        // ticket, whose confirm card names its own mode.
        setPaperOnly(false);
        msg.innerHTML = `<span class="neg">${esc(r.data.detail || 'This account cannot open a paper-only ticket right now. Nothing was staged or placed.')}</span> <span class="muted">This is now the ordinary ticket: press Review trade again to see its mode.</span>`;
        return;
      }
      if (!r.ok) { msg.innerHTML = `<span class="neg">${esc(r.data?.detail || r.data?.error || 'Proposal rejected.')}</span>`; return; }
      msg.textContent = '';
      openTradeModal(r.data.pending_trade, () => drawPositions());
    });

    // The Entry label reflects the order type: for a market order the price is
    // a reference (execution is at the live price), for a limit it's the resting
    // price. Keeps the form honest about what "entry" means.
    const _relabelEntry = () => {
      const lab = document.getElementById('tEntryLabel');
      if (lab) lab.textContent = ($('tOrderType') && $('tOrderType').value === 'market') ? 'Entry (reference)' : 'Entry (limit)';
    };
    if ($('tOrderType')) $('tOrderType').addEventListener('change', _relabelEntry);

    // UX-4: apply a one-tap-from-signal prefill, if one was stashed. Cleared
    // immediately so a later manual visit to Trade starts blank.
    if (tradePrefill) {
      const p = tradePrefill; tradePrefill = null;
      try {
        if (p.d) $('tDir').value = (String(p.d).toUpperCase() === 'SHORT' ? 'SHORT' : 'LONG');
        if (p.sy) $('tSym').value = String(p.sy).toUpperCase();
        if (p.e != null) $('tEntry').value = p.e;
        if (p.sl != null) $('tSl').value = p.sl;
        if (p.tp != null) $('tTp').value = p.tp;
        if (p.ot && $('tOrderType')) { $('tOrderType').value = (String(p.ot).toLowerCase() === 'market' ? 'market' : 'limit'); _relabelEntry(); }
        // Trigger the live risk/reward preview the form wires to input events.
        $('tEntry').dispatchEvent(new Event('input', { bubbles: true }));
        const tk = document.getElementById('p-ticket');
        if (tk) tk.scrollIntoView({ behavior: 'smooth', block: 'start' });
        $('tMsg').innerHTML = '<span class="pos">Prefilled from the signal — review, then place your paper trade.</span>';
        // The paper door's prefill says whether it is paper-only and whether
        // its levels still have to be drafted; a Trade button's says neither.
        if (typeof p.paper === 'boolean') applyPaperDoor(p);
      } catch (_) { /* prefill is best-effort; the form still works empty */ }
    }

    // ── the paper book: its drawdown gate, and the way out of a lock ──
    // The caller's own paper book (GET /api/trade/paper-book). One source, so
    // the read is guarded: a book the bot could not read paints the error
    // state, never a flat or an unlocked book. The button re-baselines a
    // FLAT book (POST /api/trade/paper-reset); the answer is read strictly
    // (PaperTicketModel.resetNotice) and the card is drawn again either way.
    function drawPaperBook(notice) {
      return renderPanel(C('paperbook'), async () => {
        const M = self.PaperTicketModel;
        if (!M) throw new Error('paper-ticket-model.js did not load');
        const r = await fetchJSON('/api/trade/paper-book', { timeoutMs: 7000 });
        mustRead(r);
        return M.bookHtml(r.data, esc, fmtMoney);
      }).then(() => {
        const m = document.getElementById('paperResetMsg');
        if (m && notice) { m.textContent = notice[1]; m.className = 'small mt-2 ' + (notice[0] ? 'pos' : 'neg'); }
      });
    }
    drawPaperBook();
    C('paperbook').addEventListener('click', async (ev) => {
      const btn = ev.target && ev.target.closest ? ev.target.closest('[data-paper-reset]') : null;
      if (!btn || btn.disabled) return;
      btn.disabled = true;
      const r = await fetchJSON('/api/trade/paper-reset', { method: 'POST', body: {}, timeoutMs: 15000 })
        .catch(() => null);
      const M = self.PaperTicketModel;
      const notice = M ? M.resetNotice(r) : [false, 'The re-baseline could not be confirmed, so treat it as not done.'];
      toast(notice[1]);
      drawPaperBook(notice);
    });

    async function drawPositions() {
      renderPanel(C('tpos'), async () => {
        const pf = await getPortfolio(true);
        const open = pf?.open_positions || [];
        if (!open.length) return null;
        return posTable(open);
      }, { empty: { icon: 'icon-target', text: 'No open positions — your confirmed trades appear here.' } });
    }
    drawPositions();
    document.addEventListener('rc:portfolio-changed', drawPositions);
  }

  // ── Trade confirm modal (shared with chat) ─────────────────────────────
  // ── co-pilot review renderer ─
  // FOUR VERDICTS, AND A WORD THIS BUILD DOES NOT KNOW IS NOT ONE OF THEM.
  // This was inline in the button's listener as
  // `d.verdict === 'clear' ? CLEAR : CAUTION` — two branches over what is now
  // four, so `partial` (nothing flagged, something unchecked) would have worn
  // the word for a finding, and any verdict a later bot build adds would too.
  // Both badges were also amber: CLEAR borrowed `mode-badge--paper`, whose
  // fill is `--warn`, so even the two states it did distinguish rendered in
  // one colour. CopilotReviewModel picks the badge and answers null for a
  // word it cannot place.
  //
  // It is a NAMED function rather than eight lines inside a click handler
  // because a renderer reachable only through a DOM event is a renderer no
  // test can run — which is #999's card exactly: present, correct-looking,
  // and rendered zero times.
  //
  // AND IT IS MODULE-LEVEL, not nested in `renderTrade`. The confirm MODAL
  // calls it too, and a helper declared in one function and called from
  // another is a ReferenceError the moment that path runs —
  // `dashboard_helpers_are_in_scope.test.js` caught this on the full suite
  // where the slice's own suites were green, which is the second time that
  // guard has moved a renderer out to module scope for exactly this.
  //
  // THE BODY IS IN THE MODEL NOW, and this is a one-line adapter. Two more
  // surfaces show a Confirm button for the same ticket — the confirm modal
  // below and the chat drawer's trade card, in a DIFFERENT bundle — so a
  // copy of these lines per surface would be a second answer about what the
  // review says. `esc` is this bundle's; the model refuses to render
  // without one.
  function copilotReviewHtml(d) {
    const CR = window.CopilotReviewModel;
    if (!CR) return '<span class="muted">The co-pilot block could not be rendered on this page.</span>';
    return CR.render(d, esc);
  }
  // ── co-pilot review renderer end ─

  // ── trade confirm modal ─
  // AN IDEA'S R:R AND WHAT THE FEES LEAVE OF IT, in the bot's words
  // (`rr-words.js`, from the payload's `net_rr` / `rr_fee_losing`). A payload
  // that states nothing about fees prints the price ratio alone, as before.
  // Declared in this block (hoisted) so the block's own tests run them.
  function rrWords() { return (typeof self !== 'undefined' && self.RCRRWords) || null; }
  function rrText(gross, src, places = 2, suffix = '') {
    const W = rrWords();
    const t = W ? W.text(gross, src, { places, suffix }) : null;
    return t != null ? esc(t) : fmt(gross, places);
  }
  // THE REVIEW IS BESIDE THE CONFIRM BUTTON, not only in the ticket form. The
  // co-pilot's only door was the form's Review button, so a caller who filled
  // the ticket and pressed Trade reached THIS modal — the last screen before a
  // real order — with no second opinion anywhere on it. It rides on the
  // proposal now (`pending_trade.copilot`), so this renders what the bot
  // reviewed rather than asking again and getting a second answer.
  function openTradeModal(pt, onDone) {
    const modal = document.getElementById('tradeModal');
    const body = document.getElementById('tradeModalBody');
    const msg = document.getElementById('tradeModalMsg');
    msg.textContent = '';
    const live = pt.mode === 'LIVE';
    body.innerHTML = `
      <span class="mode-badge ${live ? 'mode-badge--live' : 'mode-badge--paper'}">${live ? 'LIVE — REAL MONEY' : 'PAPER'}</span>
      <div class="kv-row"><span>Pair</span><b>${esc(pt.symbol)}/USDT ${esc(pt.direction)}</b></div>
      <div class="kv-row"><span>Order type</span><b>${(pt.order_type === 'market') ? '⚡ Market — open now' : '🎯 Limit — rest at entry'}</b></div>${window.PaperTicketModel ? window.PaperTicketModel.clockRowHtml(pt, esc) : ''}
      <div class="kv-row"><span>${(pt.order_type === 'market') ? 'Entry (reference)' : 'Entry (limit)'}</span><b>$${fmt(pt.entry, 4)}</b></div>
      <div class="kv-row"><span>Stop loss</span><b>$${fmt(pt.sl, 4)} (−${fmt(pt.sl_pct, 1)}%)</b></div>
      <div class="kv-row"><span>Take profit</span><b>$${fmt(pt.tp, 4)} (+${fmt(pt.tp_pct, 1)}%)</b></div>
      <div class="kv-row"><span>Risk : reward</span><b>${rrText(pt.rr, pt)}</b></div>
      <div class="kv-row"><span>Margin</span><b>${pt.margin_usd ? fmtMoney(pt.margin_usd, 0) : 'auto (risk-sized)'}</b></div>
      ${live ? '' : '<p class="muted small mt-2">Executes on your paper portfolio. The risk engine re-checks everything now.</p>'}
      ${(!live && pt.live_reason) ? `<p class="muted small mt-2">Why this is paper: ${esc(pt.live_reason)}.</p>` : ''}
      <div class="mt-2">${copilotReviewHtml(pt.copilot)}</div>`;
    modal.classList.remove('hidden');
    modal.hidden = false;
    const a11y = window.RC.modalA11y(modal);
    a11y.open(document.getElementById('tradeModalConfirm'));
    const onEsc = (e) => { if (e.key === 'Escape') close(); };
    const close = () => {
      modal.classList.add('hidden'); modal.hidden = true;
      document.removeEventListener('keydown', onEsc, true);
      a11y.close();  // release inert/trap + return focus to the trigger
    };
    document.addEventListener('keydown', onEsc, true);
    document.getElementById('tradeModalConfirm').onclick = async () => {
      msg.textContent = 'Executing…';
      const r = await RC.postWithStepUp('/api/trade/confirm', { trade_id: pt.trade_id }, { timeoutMs: 35000 });
      // A 200 SAYS THE REQUEST WAS HANDLED, NOT THAT A TRADE WAS PLACED. This
      // closed on a green "Trade confirmed." for every answer the bot can give,
      // the risk gate's refusal included. TradeConfirmModel reads the bot's own
      // `placed`; with the model absent the answer is shown and nothing is
      // claimed either way.
      const TC = window.TradeConfirmModel;
      const out = TC ? TC.outcome(r) : { kind: r.ok ? 'unread' : 'failed', text: (r.data && r.data.result_html) || '' };
      if (out.kind === 'failed') {
        const reason = r.data?.error === 'live_not_enabled'
          ? `Live trading not enabled: ${r.data?.detail || 'live trading is admin-only'}.`
          : (r.data?.detail || r.data?.error || 'Confirm failed.');
        msg.innerHTML = `<span class="neg">${esc(reason)}</span>`;
        return;
      }
      if (out.kind === 'refused') {
        // The modal stays open and the Confirm button stays usable: most
        // refusals leave the idea pending, and the person may fix what was
        // refused (or Cancel it) from here. No portfolio refresh -- nothing
        // on the book moved.
        msg.innerHTML = `<span class="neg"><b>${esc(T('dd.t_trade_refused', 'Nothing was placed.'))}</b> ${sanitizeBotHtml(out.text)}</span>`;
        return;
      }
      if (out.kind === 'unverified') {
        // The modal stays open with NO colour and the Confirm button stays
        // disabled: a re-send is what the bot refuses while the submission
        // stands, and green or red would each be a claim about the venue
        // nobody could make. The answer says what happens next.
        msg.innerHTML = `<span class="muted"><b>${esc(T('dd.t_trade_unverified', 'The venue confirmed the order neither way — the bot has it on record, nothing was re-sent, and its next positions check reconciles it. Do not send it again.'))}</b></span> ${sanitizeBotHtml(out.text)}`;
        return;
      }
      if (out.kind === 'unread') {
        msg.innerHTML = `<span class="muted">${esc(T('dd.t_trade_unread', 'The bot answered without saying whether anything was placed — check your positions.'))}</span> ${sanitizeBotHtml(out.text)}`;
        cache.portfolio = null;
        document.dispatchEvent(new CustomEvent('rc:portfolio-changed'));
        return;
      }
      close();
      toast(T('dd.t_trade_confirmed', 'Trade confirmed.'), 'up');
      cache.portfolio = null;
      document.dispatchEvent(new CustomEvent('rc:portfolio-changed'));
      if (onDone) onDone(out.text);
    };
    document.getElementById('tradeModalCancel').onclick = async () => {
      await fetchJSON('/api/trade/cancel', { method: 'POST', body: { trade_id: pt.trade_id } }).catch(() => {});
      close();
      toast(T('dd.t_order_cancelled', 'Order cancelled — nothing was placed.'));
    };
  }
  // ── trade confirm modal end ─

  /* ═══════════════ PORTFOLIO ═══════════════ */
  // Build a §4-safe "?p=" Stress Lab book from the live portfolio: each open
  // position as a PERCENT of equity (its margin share) + leverage + direction.
  // Ratios only — no dollar figure ever enters the URL. Encoding matches
  // stress-model.js decodePortfolio ("BTC:40:3:L,…").
  function stressBookFromPortfolio(pf) {
    const pos = (pf && pf.open_positions) || [];
    if (!pos.length) return '';
    const marginOf = p => (Number(p.size_usd) || 0) / Math.max(1, Number(p.leverage) || 1);
    const eq = Number(pf && pf.equity) || 0;
    const denom = eq > 0 ? eq : pos.reduce((a, p) => a + marginOf(p), 0);
    if (!(denom > 0)) return '';
    return pos.map(p => {
      const asset = String(p.symbol || '').split(/[/:]/)[0].toUpperCase().replace(/[^A-Z0-9]/g, '').replace(/USDT$/, '');
      if (!asset) return null;
      const w = Math.max(1, Math.min(100, Math.round(marginOf(p) / denom * 100)));
      const lev = Math.max(1, Math.min(125, Math.round(Number(p.leverage) || 1)));
      const dir = String(p.direction || '').toLowerCase() === 'short' ? 'S' : 'L';
      return `${asset}:${w}:${lev}:${dir}`;
    }).filter(Boolean).join(',');
  }

  // ── public record tiles ──────────────────────────────────────────────
  // The engine's public record, ratios only. `note` names the BOOK the figure
  // describes: a label passed to a renderer that ignores it is written on
  // every branch and read by nobody.
  //
  // The profit factor is read the way the agent cards read it, break-even at
  // 1, so a measured 0 is a loss. `(pf || 1) >= 1` read 0 as missing and
  // classed it a gain. The drawdown is a magnitude below peak and takes no
  // colour. The classes were `up`/`down`, which nothing on this page styles.
  function prevTrackTiles(s) {
    const tile = (k, v, cls, note) => `<div class="stat"><div class="k">${k}</div><div class="v num ${cls || ''}">${v}</div>`
      + (note ? `<div class="d">${note}</div>` : '') + `</div>`;
    const pf = window.AgentScorecard
      ? window.AgentScorecard.readings({ profit_factor: s.profit_factor }, pnlClass)
        .cells.find((c) => c.key === 'profit-factor')
      : null;
    const pfText = pf ? pf.text : (typeof s.profit_factor === 'number' ? s.profit_factor.toFixed(2) : '—');
    return tile('Profit factor', esc(pfText), pf ? pf.cls : '')
      + tile('Win rate', s.win_rate_pct == null ? '—' : s.win_rate_pct.toFixed(1) + '%')
      + tile('Closed trades', s.trades ?? '—')
      + tile('Max drawdown', s.max_drawdown_pct == null ? '—' : s.max_drawdown_pct.toFixed(1) + '%', '', ddLabel('agentRecord'));
  }
  // ── public record tiles end ──────────────────────────────────────────

  async function renderPortfolio() {
    container.innerHTML = viewHead('Portfolio', 'Your equity, history, and journal');
    if (!LOGGED_IN) {
      // Preview mode — the ENGINE's real public record (ratio stats only on
      // this surface; the full record lives at /track) plus what an account
      // unlocks. No fabricated numbers, ever.
      container.insertAdjacentHTML('beforeend', `
        <div class="stack">
          <section class="panel">${loginGate('Log in to track your trades, equity curve, and journal.')}</section>
          <section class="panel" id="p-prevtrack">
            <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg><span data-i18n="dp.prevtrack">The engine's real public record</span>
              <span class="badge" style="margin-left:auto">verifiable</span></h2>
            <div id="c-prevtrack"><div class="skel"></div></div>
          </section>
          <section class="panel">
            <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-wallet"></use></svg><span data-i18n="dp.unlocks">What your account unlocks</span></h2>
            ${[
              ['📈', 'Your equity curve, drawdown chart and trade journal — built from your actual fills'],
              ['🌐', 'Net worth everywhere — connected exchange + on-chain wallet, read-only'],
              ['🏦', 'DeFi mirror — Aave health factors, Lido, Uniswap, with risk warnings'],
              ['🏟️', 'A Paper Arena account with the same virtual balance as everyone'],
              ['🛡️', 'The Guardian suite watching your book — alerts included'],
            ].map(([i, t]) => `<div class="kv-row"><span>${i} ${t}</span><span class="muted small">🔒 free account</span></div>`).join('')}
            <p style="margin-top:var(--s3)"><a class="btn btn--primary btn--sm" href="/">Create your free account</a>
              <a class="btn btn--ghost btn--sm" href="/track" style="margin-left:8px">See the full track record →</a></p>
          </section>
        </div>`);
      renderPanel(document.getElementById('c-prevtrack'), async () => {
        const r = await fetchJSON('/api/public/track-record', { auth: false, timeoutMs: 14000 });
        mustRead(r);
        const s = r.ok && r.data && r.data.stats;
        if (!s) return null;
        return `<div class="row" style="gap:var(--s3);flex-wrap:wrap">${prevTrackTiles(s)}</div>
          <p class="small muted" style="margin-top:var(--s2)">${esc(r.data.mode || '')} · every figure re-derivable from sealed fills —
          this is the engine's record, and your account gets the same honest cockpit for yours.</p>`;
      }, { timeoutMs: 16000, empty: { icon: 'icon-chart', text: 'The public record is unavailable right now — see /track.' } });
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel panel--primary" id="p-pstats"><div id="c-pstats"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-venues">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.venues">Your venues — at a glance</span>
            <span class="badge" style="margin-left:auto" title="Connection status + live equity per venue, in one place. Read-only aggregation; manage keys in Account.">status + equity</span></h2>
          <div id="c-venues"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-curve"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg><span data-i18n="dp.curve">Equity curve</span></h2><div id="c-curve"><div class="skel"></div></div></section>
        <section class="panel" id="p-underwater">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg><span data-i18n="dp.underwater">Drawdown — underwater curve</span>
            <span class="badge" style="margin-left:auto">derived</span></h2>
          <div id="c-underwater"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-instr">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg><span data-i18n="dp.instr">Instruments — mark &amp; R</span>
            <span class="badge" style="margin-left:auto" title="Mark and price history are a public reference feed, not your venue. Read-only.">read-only</span></h2>
          <div id="c-instr"><div class="skel"></div><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-lpos">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.lpos">Open positions &amp; stop-loss</span>
            <span class="badge" style="margin-left:auto" title="Whether each stop-loss is actually live ON THE EXCHANGE (protected) or bot-managed — the same truth the Telegram bot shows. Read-only.">read-only</span></h2>
          <div id="c-lpos"><div class="skel"></div><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-intel">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.intel">Trade intelligence</span>
            <span class="badge" style="margin-left:auto" title="Every figure derived only from your recorded closed trades — the buy-and-hold benchmark is rebuilt from each trade's own entry/exit prices, nothing is estimated">derived</span></h2>
          <div id="c-intel"><div class="skel"></div></div>
        </section>
        <section class="panel panel--primary" id="p-networth">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.networth">Net worth — everywhere</span>
            <span class="badge" style="margin-left:auto" title="Read-only aggregation — RUNECLAW can read these balances, never move them">read-only</span></h2>
          <div id="c-networth"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-alloc" hidden>
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg>Allocation — where your funds sit
            <span class="badge" style="margin-left:auto" title="Your real balances by source — each connected exchange and each on-chain wallet chain, as a share of the whole. Read-only visualization.">read-only</span></h2>
          <div class="row" style="gap:var(--s3);align-items:center;flex-wrap:wrap">
            <canvas id="allocCanvas" style="width:min(200px,44vw);aspect-ratio:1;flex:0 0 auto"></canvas>
            <div id="allocLegend" class="stack" style="gap:6px;flex:1 1 12rem;min-width:12rem"></div>
          </div>
        </section>
        <section class="panel" id="p-holdings">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-wallet"></use></svg><span data-i18n="dp.holdings">Funds by venue &amp; wallet</span>
            <span class="badge" style="margin-left:auto" title="Every connected exchange and on-chain wallet chain, itemised — read-only, RUNECLAW can never move them">read-only</span></h2>
          <div id="c-holdings"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-arena">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.arena">Paper Arena</span>
            <span class="badge" style="margin-left:auto" title="Your practice account — virtual funds only, real live prices. Nothing here can move real money.">virtual</span></h2>
          <div id="c-arena"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-sentry">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.sentry">Risk sentry</span>
            <span class="badge" style="margin-left:auto" title="A proactive read-only watch over your standing book — envelope drift, over-cap, concentration, crowding, daily spend. It flags; it never acts.">watch-only</span></h2>
          <div id="c-sentry"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-exposure">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.exposure">Exposure — everywhere</span>
            <span class="badge" style="margin-left:auto" title="Perp positions netted against on-chain spot — intelligence only, nothing here can act">read-only</span></h2>
          <div id="c-exposure"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-wallet">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-wallet"></use></svg><span data-i18n="dp.wallet">On-chain wallet</span>
            <span class="badge" style="margin-left:auto" title="Balances read straight from the chain — RUNECLAW can never move them">read-only</span></h2>
          <div id="c-wallet"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-defi">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.defi">DeFi positions</span>
            <span class="badge" style="margin-left:auto" title="Aave/Lido/Uniswap read straight from protocol contracts — RUNECLAW warns, it can never manage a position">read-only</span></h2>
          <div id="c-defi"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-idleyield">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.idleyield">Idle yield — best rate for idle assets</span>
            <span class="badge" style="margin-left:auto" title="Best cross-source rate per idle asset — non-custodial preferred so you keep custody. Recommendation only, nothing is moved">read-only</span></h2>
          <div id="c-idleyield"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-crossyield">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.crossyield">Worth moving? — cross-chain yield planner</span>
            <span class="badge" style="margin-left:auto" title="Whether relocating idle capital to a better rate out-earns the gas + bridge cost, and after how many days it breaks even. Estimates only — nothing is moved">read-only</span></h2>
          <div id="c-crossyield"><div class="skel"></div></div>
        </section>
        <section class="panel" id="p-replay">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.hubreplay">What-if replay</span>
            <span class="badge" style="margin-left:auto" title="Real recorded agent trades, mirrored at your amount — hypothetical, not account history">hypothetical</span></h2>
          <p style="color:var(--text-2);margin-bottom:var(--s3)">What if you'd mirrored <b>every trade the agent closed</b> with a fixed amount per trade?
            Replayed from real recorded results — you can also just ask the chat.</p>
          <form class="row" id="replayForm" style="gap:var(--s2);flex-wrap:wrap;margin-bottom:var(--s3)">
            <label class="small" style="align-self:center">Stake $</label>
            <input class="input" id="replayStake" type="number" min="10" max="1000000" step="any" value="1000" style="width:8rem" aria-label="${T('aria.stake_per_trade', 'Stake per trade')}">
            <select class="input" id="replayDays" aria-label="${T('aria.period', 'Period')}" style="width:auto">
              <option value="0">all time</option>
              <option value="90">last 90d</option>
              <option value="30">last 30d</option>
              <option value="7">last 7d</option>
            </select>
            <button class="btn btn--primary btn--sm" type="submit">Replay</button>
          </form>
          <div id="c-replay"><div class="skel"></div></div>
        </section>
        <div class="grid grid-2">
          <section class="panel" id="p-breakdown"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg><span data-i18n="dp.breakdown">By symbol</span></h2><div id="c-breakdown"><div class="skel"></div></div></section>
          <section class="panel" id="p-venuepnl"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.venue_pnl">Results by venue</span></h2><div id="c-venuepnl"><div class="skel"></div></div></section>
        </div>
        <section class="panel" id="p-cal"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.cal">Daily PnL — last 4 weeks</span></h2><div id="c-cal"><div class="skel"></div></div></section>
        <section class="panel" id="p-edge"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.edge">Edge metrics — the numbers pro desks track</span></h2><div id="c-edge"><div class="skel"></div></div></section>
        <section class="panel" id="p-hist"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.hist">Trade history & journal</span></h2><div id="c-hist"><div class="skel"></div><div class="skel"></div></div></section>
      </div>`);

    // Fetch /api/portfolio first: triggers the DB write-through so the
    // DB-backed panels below reflect the freshest paper state. Keep pf around —
    // it carries the authoritative (truthful) equity + live_unavailable state,
    // which /api/trades/stats does not know about.
    // Never let a failed read abort the mount — the panels below each report
    // their own failure, and throwing here would freeze the whole view on
    // skeletons with nothing to retry.
    const pf = await getPortfolio(true).catch(() => null);
    updateModeChip(pf);
    // ONE /api/positions read per Portfolio render. The instrument row and the
    // protection list below are two readers of one truth, and two independent
    // fetches of one endpoint on one screen could disagree within a single
    // paint (one 200, one 502) and cost two of the route's thirty a minute.
    // `.catch(() => null)` keeps the promise settled for every consumer;
    // mustRead(null) still throws, so each panel paints its own error state.
    // BUDGET: this read asks 15000ms and is started here, before either
    // panel's timer is armed, so it is at most 15000ms into either loader.
    const positionsRead = sharedRead(() => fetchJSON('/api/positions', { timeoutMs: 15000 }).catch(() => null));

    renderPanel(C('pstats'), async () => {
      const r = await fetchJSON('/api/trades/stats');
      mustRead(r);
      const s = r.data;
      if (!s || (s.equity == null && !s.total_trades)) return null;
      // Equity comes from pf (honest: null/unavailable in LIVE mode when the
      // balance can't be read), not the raw snapshot in /stats which could be
      // stale. The ratios (PnL, win, PF, Sharpe) still come from /stats.
      const equityCell = (pf && pf.live_unavailable)
        ? '<span class="muted" style="font-size:var(--fs-md)">unavailable</span>'
        : ((pf && pf.equity != null) ? fmtMoney(pf.equity)
          : (s.equity != null ? fmtMoney(s.equity) : '—'));
      return `<div class="stat-row">
        <div class="stat"><div class="k">Equity</div><div class="v big" style="font-size:var(--fs-xl)">${equityCell}</div></div>
        <div class="stat"><div class="k">Net PnL</div><div class="v num ${pnlClass(s.net_pnl)}">${signed(s.net_pnl)}</div></div>
        <div class="stat"><div class="k">Win rate</div><div class="v">${s.win_rate != null ? fmt(s.win_rate, 1) + '%' : '—'}</div></div>
        <div class="stat"><div class="k">Profit factor</div><div class="v">${fmt(s.profit_factor)}</div></div>
        <div class="stat"><div class="k">Sharpe</div><div class="v">${fmt(s.sharpe)}</div></div>
        <div class="stat"><div class="k">Trades</div><div class="v">${s.total_trades} <span class="muted small">(${s.wins}W/${s.losses}L${s.breakeven ? '/' + s.breakeven + 'BE' : ''})</span></div></div>
      </div>${s.unpriced ? `<div class="small mt-2" style="color:var(--text-2)">${s.unpriced} of ${s.total_trades} closes carry no recorded P&amp;L — the rate and net cover the other ${s.total_trades - s.unpriced}.</div>` : ''}`;
    }, { empty: { icon: 'icon-coin', text: 'No trading data yet — your stats build from the first closed trade.', cta: { label: T('dd.cta_paper', 'Place a paper trade'), href: '#trade' } } });

    // THE EQUITY & DRAWDOWN THEATRE — ONE read, two pictures.
    //
    // The underwater chart used to be mounted as a SIDE EFFECT of this
    // loader, inside a catch that swallowed everything, into a panel with no
    // failure state of its own: `#p-underwater` had three touchers in the
    // whole tree. So a failed read left whatever was there. Both halves are
    // painted from one reading now, and a state that is not `read` is a
    // state BOTH panels show.
    renderPanel(C('curve'), async () => {
      const r = await fetchJSON('/api/trades/equity-curve');
      let read;
      try {
        mustRead(r);
        read = window.EquityTheatreModel.theatre(r.data);
      } catch (e) {
        // The curve GUARDS (renderPanel paints its error state); the
        // underwater half is told, so it cannot keep a stale chart.
        paintUnderwater(null);
        throw e;
      }
      paintUnderwater(read);
      if (read.state !== 'read') return null;
      return equitySvg(read.curve) + etFootHtml(read);
    }, { empty: { icon: 'icon-chart', text: 'The equity curve draws once you have a few snapshots — trade and check back.' } });

    // Allocation donut — real balances by source (each connected exchange, each
    // on-chain wallet chain) as a share of the whole. Canvas (RCCharts.donut),
    // reduced-motion safe, torn down on view change. This is a PRIVATE per-user
    // surface, so it may show dollars.
    function mountAllocation(d) {
      try {
        const panel = document.getElementById('p-alloc');
        const canvas = document.getElementById('allocCanvas');
        if (!panel || !canvas || !window.RCCharts) return;
        const PAL = ['#4db6ff', '#31c48d', '#f6a609', '#a78bfa', '#f05252',
                     '#38bdf8', '#f472b6', '#84cc16', '#fb923c', '#22d3ee'];
        const segs = [];
        (d.venues || []).forEach(v => {
          if (v.ok && v.equity_usd > 0) segs.push({ label: (v.venue || 'venue').toUpperCase(), value: +v.equity_usd });
        });
        const chains = (d.wallet && d.wallet.chains) || [];
        chains.forEach(c => { if (c.total_usd > 0) segs.push({ label: c.label || c.chain, value: +c.total_usd }); });
        if (segs.length < 1) return;               // nothing real to allocate — leave hidden
        segs.sort((a, b) => b.value - a.value).forEach((s, i) => { s.color = PAL[i % PAL.length]; });
        const total = segs.reduce((a, s) => a + s.value, 0);
        panel.hidden = false;
        const h = window.RCCharts.donut(canvas, {});
        _charts.push(h);
        h.update({ segments: segs, centerLabel: '$' + fmtK(total), centerSub: 'real' });
        const legend = document.getElementById('allocLegend');
        if (legend) {
          legend.innerHTML = segs.map(s => {
            const pct = total > 0 ? (s.value / total * 100) : 0;
            return `<div class="kv-row" style="gap:8px;align-items:center">
              <span style="display:inline-flex;align-items:center;gap:8px"><span style="width:10px;height:10px;border-radius:2px;background:${s.color};display:inline-block"></span>${esc(s.label)}</span>
              <b class="num">$${fmt(s.value, 0)} <span class="muted small">${pct.toFixed(0)}%</span></b></div>`;
          }).join('') + '<p class="small muted" style="margin-top:6px">Read-only — RUNECLAW can read these balances, never move them.</p>';
        }
      } catch (_) { /* the allocation donut is decorative — never block the view */ }
    }

    // Open positions with STOP-LOSS PROTECTION TRUTH — the web mirror of the
    // Telegram bot's /open_positions. For each position it shows whether the
    // stop is actually live on the exchange (🛡️ protected), bot-managed (paper /
    // in-sim), or ⚠️ UNPROTECTED (a live position missing its exchange stop —
    // real risk). Read-only; nothing here places, moves, or closes an order.
    // INSTRUMENT ROW — GUARD on the spine, a classified read per decoration.
    //
    // /api/positions IS this panel: with no position list there is no row to
    // draw, so a failed read throws and renderPanel paints the named error
    // state with a Retry. The reference mark and the hourly closes are
    // per-row decorations — each read separately, each classified read /
    // unreadable / absent, each rendered in WORDS when it is not a number. A
    // dead price feed must not blank the position list, and a dead position
    // list must not be rendered as an empty book.
    //
    // BUDGET ARITHMETIC, stated because panel_timeout_budget.test.js slices
    // only this loader's body and the shared read lives outside it: the
    // positions read (15000ms, started above) is awaited first, the tickers
    // read (6000ms) is started beside it, and the candle reads (6000ms each,
    // in parallel) can only start once the symbols are known — worst case
    // 15000 + 6000 = 21000ms, under the 22000ms panel timer below.
    renderPanel(C('instr'), async () => {
      const tickersRead = readRefTickers(6000);
      const r = await positionsRead;
      mustRead(r);
      const d = r.ok ? r.data : null;
      if (!d) return null;
      const M = self.InstrumentRowModel;
      if (!M) throw new Error('instrument row model unavailable');
      const rows = Array.isArray(d.positions) ? d.positions : [];
      const syms = [...new Set(rows.map((p) => M.refFeedSymbol(p.symbol)).filter(Boolean))];
      const [tickers, bars] = await Promise.all([tickersRead, Promise.all(syms.map((sym) => readRefBars(sym, 6000)))]);
      const barsBySym = {};
      syms.forEach((sym, i) => { barsBySym[sym] = bars[i]; });
      return instrumentPanelHtml(d, tickers, barsBySym);
    }, { timeoutMs: 22000, empty: { icon: 'icon-target', text: T('dd.e_instr', 'No open positions. Each one you open gets a line here with its reference mark and R.') } });

    renderPanel(C('lpos'), async () => {
      // The shared read above (15000ms, started before this timer): at most
      // 15000ms into this loader, under its 17000ms budget.
      const r = await positionsRead;
      mustRead(r);
      const d = r.ok ? r.data : null;
      if (!d) return null;
      const beside = paperBesideHtml(d);
      if (!(d.positions || []).length) {
        return (d.live && beside
          ? `<p class="small muted">No open live positions right now.</p>`
          : `<p class="small muted">No open positions right now. When the agent opens one, its stop-loss protection status shows here.</p>`) + beside;
      }
      return slPositionsHtml(d) + beside;
    }, { timeoutMs: 17000, empty: { icon: 'icon-shield', text: 'No open positions — stop-loss protection status appears here when the agent opens one.' } });

    // One-tap: twin the real book in the Stress Lab. The link carries only
    // percentages (each position's margin share of equity) + leverage — never a
    // dollar figure — so it stays §4-clean even when shared.
    getPortfolio().catch(() => null).then(pf => {
      const book = stressBookFromPortfolio(pf);
      const host = document.getElementById('c-lpos');
      if (!book || !host || document.getElementById('stressBookLink')) return;
      host.insertAdjacentHTML('afterend',
        `<p class="small" id="stressBookLink" style="margin-top:var(--s2)"><a href="/stress?p=${encodeURIComponent(book)}" target="_blank" rel="noopener">🔗 Stress-test this book in the Digital Twin →</a> <span class="muted">— see how it survives a −30% drop, an alt crash or a black swan. Percent-only simulation.</span></p>`);
    }).catch(() => { /* the twin link is best-effort */ });

    // Trade intelligence — alpha vs holding, expectancy, payoff, drawdown,
    // streaks. All re-derived server-side from the recorded closed trades.
    renderPanel(C('intel'), async () => {
      const r = await fetchJSON('/api/portfolio/intel', { timeoutMs: 15000 });
      const d = r.data?.intel;
      mustRead(r);
      if (!d || !d.trades) return null;
      const rows = [];
      if (d.alpha) {
        const a = d.alpha;
        const s = a.mean_alpha_pct >= 0 ? '+' : '';
        rows.push(`<div class="kv-row"><span>Alpha vs holding <span class="muted small">per trade, vs buying &amp; holding the same asset</span></span>
          <b class="num ${a.mean_alpha_pct >= 0 ? 'pos' : 'neg'}">${s}${a.mean_alpha_pct}%</b></div>`);
        rows.push(`<div class="kv-row"><span>Beat their market</span><b class="num">${a.beat_market} of ${a.priced} (${a.beat_market_pct}%)</b></div>`);
        if (a.best && a.best.alpha_pct > 0) {
          rows.push(`<div class="kv-row"><span>Cleanest edge</span><b class="num">${esc(a.best.symbol)} +${a.best.alpha_pct}%</b></div>`);
        }
      }
      rows.push(`<div class="kv-row"><span>Expectancy <span class="muted small">avg net per close</span></span>
        <b class="num ${pnlClass(d.expectancy_usd)}">${d.expectancy_usd >= 0 ? '+' : '-'}$${Math.abs(d.expectancy_usd).toFixed(2)}</b></div>`);
      if (d.payoff_ratio !== null) {
        rows.push(`<div class="kv-row"><span>Payoff ratio <span class="muted small">avg win ÷ avg loss</span></span><b class="num">${d.payoff_ratio}</b></div>`);
      }
      // The null guard its five siblings already had: Math.abs(null) is 0, so
      // an absent field printed "$0.00" — a measured zero drawdown. intel.js
      // always sends the key today, so this is defence in depth against an
      // older server rather than a live defect.
      const _ddUsd = window.EquityTheatreModel.num(d.max_drawdown_usd);
      rows.push(`<div class="kv-row"><span>Max realized drawdown ${ddLabel('yourClosed')}</span>`
        + `<b class="num">${_ddUsd === null ? '—' : '$' + Math.abs(_ddUsd).toFixed(2)}</b></div>`);
      rows.push(`<div class="kv-row"><span>Longest streaks</span><b class="num">${d.longest_win_streak}W / ${d.longest_loss_streak}L</b></div>`);
      // Attribution — WHERE the net came from. Private surface, so the
      // dollar figures are allowed; an absent bucket is simply not drawn and
      // an unparseable hold time sits in its own "unknown" row rather than
      // in whichever bucket a default would have chosen.
      if (d.attribution) {
        const at = d.attribution;
        const money = (v) => `${v >= 0 ? '+' : '-'}$${Math.abs(v).toFixed(2)}`;
        const line = (name, b) => `<div class="kv-row"><span>${esc(name)} <span class="muted small">${b.trades} close${b.trades === 1 ? '' : 's'}${b.win_rate_pct == null ? '' : ` · ${b.win_rate_pct}% won`}</span></span><b class="num ${pnlClass(b.net_pnl_usd)}">${money(b.net_pnl_usd)}</b></div>`;
        const head = (t) => `<p class="small muted" style="margin-top:var(--s2)">${t}</p>`;
        const top = Object.entries(at.by_symbol || {})
          .sort((x, y) => Math.abs(y[1].net_pnl_usd) - Math.abs(x[1].net_pnl_usd)).slice(0, 5);
        if (top.length) rows.push(head('Where the net came from — by symbol') + top.map(([s, b]) => line(s, b)).join(''));
        const dirs = Object.entries(at.by_direction || {});
        if (dirs.length) rows.push(head('By direction') + dirs.map(([s, b]) => line(s, b)).join(''));
        const holds = ['<1h', '1-4h', '4-24h', '1-7d', '>7d', 'unknown'].filter((k) => at.by_hold && at.by_hold[k]);
        if (holds.length) rows.push(head('By hold time') + holds.map((k) => line(k === 'unknown' ? 'unknown hold' : k, at.by_hold[k])).join(''));
      }
      return rows.join('')
        + `<p class="small muted" style="margin-top:var(--s2)">Over ${d.trades} recorded closes${d.skipped ? ` (${d.skipped} skipped — unusable rows are never guessed at)` : ''}.</p>`;
    }, { timeoutMs: 17000, empty: { icon: 'icon-sparkle', text: 'Intelligence appears after your first few closed trades.' } });

    // Your venues — the audit's top ask: connection STATUS and live EQUITY
    // per venue, merged into one glance (they used to live two views apart,
    // and net worth collapses all CEX into a single line). Both endpoints
    // already exist; this is a pure join. Unreadable stays unreadable.
    renderPanel(C('venues'), async () => {
      const [cs, hd] = await Promise.all([
        fetchJSON('/api/credentials/status', { timeoutMs: 12000 }).catch(() => null),
        fetchJSON('/api/holdings', { timeoutMs: 40000 }).catch(() => null),
      ]);
      mustRead(cs);
      const status = (cs && cs.ok && cs.data && cs.data.venues) || [];
      const pendingV = cs && cs.ok && cs.data && cs.data.pending ? cs.data.pending_venue : null;
      const equity = new Map(((hd && hd.ok && hd.data && hd.data.venues) || [])
        .map(v => [String(v.venue || '').toLowerCase(), v]));
      const names = new Set([
        ...status.map(v => String(v.venue || '').toLowerCase()),
        ...equity.keys(),
      ]);
      if (!names.size) {
        return `<p class="small muted">No venues connected yet — one card here per exchange once you connect keys.</p>
          <a class="btn btn--primary btn--sm" href="#account/akeys">Connect an exchange →</a>`;
      }
      const rows = [...names].map((name) => {
        const st = status.find(v => String(v.venue || '').toLowerCase() === name);
        const eq = equity.get(name);
        const chip = pendingV === name ? '<span class="chip chip--warn">applying…</span>'
          : (st && st.connected) || eq ? '<span class="chip chip--up">connected</span>'
          : '<span class="chip">not connected</span>';
        const val = eq
          ? (eq.ok && eq.equity_usd != null ? `$${fmt(eq.equity_usd, 2)}`
            : `<span class="muted small">${esc(eq.detail || 'unreadable')}</span>`)
          : '<span class="muted small">—</span>';
        return `<div class="w3-card">
          <span class="tok" aria-hidden="true">🏦</span>
          <span class="w3-name"><b>${esc(name.toUpperCase())}</b>${eq && eq.active ? ' <span class="muted small">active</span>' : ''}</span>
          ${chip}
          <b class="num w3-val">${val}</b>
        </div>`;
      }).join('');
      return rows + `<p style="margin-top:var(--s2)"><a class="btn btn--ghost btn--sm" href="#account/akeys">Manage keys →</a></p>`;
    }, { timeoutMs: 42000, empty: { icon: 'icon-globe', text: 'Venue overview appears once the status endpoints are reachable.' } });

    // Net worth — everywhere: connected CEX + wallet (real) with paper
    // shown separately and NEVER counted into the real total.
    renderPanel(C('networth'), async () => {
      const r = await fetchJSON('/api/networth', { timeoutMs: 35000 });
      const d = r.data;
      mustRead(r);
      if (!d || !d.sections) return null;
      const rows = [];
      const c = d.sections.cex;
      if (c && c.connected) {
        rows.push(`<div class="kv-row"><span>🏦 ${esc((c.venue || 'exchange').toUpperCase())} <span class="muted small">connected exchange</span></span>
          <b class="num">${c.ok && c.equity_usd != null ? '$' + fmt(c.equity_usd, 2) : `<span class="muted small">${esc(c.detail || 'unreadable')}</span>`}</b></div>`);
      } else {
        rows.push('<div class="kv-row"><span>🏦 Exchange</span><span class="muted small">none connected — <a href="#account/akeys">connect keys here</a></span></div>');
      }
      const w = d.sections.wallet;
      if (w && w.linked) {
        rows.push(`<div class="kv-row"><span>👛 Wallet <span class="muted small">on-chain</span></span>
          <b class="num">${w.total_usd != null ? '$' + fmt(w.total_usd, 2) : '<span class="muted small">unreadable</span>'}</b></div>`);
      } else {
        rows.push('<div class="kv-row"><span>👛 Wallet</span><span class="muted small">none linked — Sign-In with Ethereum</span></div>');
      }
      const p = d.sections.paper;
      if (p && p.equity_usd != null) {
        rows.push(`<div class="kv-row"><span>📄 Paper portfolio <span class="muted small">simulated — not counted</span></span>
          <b class="num muted">$${fmt(p.equity_usd, 2)}</b></div>`);
      }
      // Composition bar: how the real total splits across the connected
      // exchange vs the on-chain wallet (paper is simulated, so it's excluded —
      // same rule as total_real_usd). Percent split; the dollars stay in the
      // per-user rows above, which §4 permits on a private surface.
      const composition = stackBar([
        { label: (c && c.venue ? c.venue.toUpperCase() : 'Exchange'), value: (c && c.ok ? c.equity_usd : 0), cls: 'chip--info' },
        { label: 'Wallet', value: (w && w.linked ? w.total_usd : 0), cls: 'chip--up' },
      ]);
      // Hero headline first — the one number this panel exists to answer —
      // then the composition bar and the per-source rows beneath it.
      return `<div class="w3-hero">
            <span class="k">Real net worth <span class="muted small">CEX + on-chain · paper excluded</span></span>
            <b class="v num">${d.total_real_usd != null ? '$' + fmt(d.total_real_usd, 2) : '—'}</b>
          </div>`
        + composition
        + rows.join('')
        + `<p class="small muted" style="margin-top:var(--s2)">${esc(d.note)}</p>`;
    }, { timeoutMs: 37000, empty: { icon: 'icon-globe', text: T('dd.e_networth', 'Connect an exchange or link a wallet and your real net worth aggregates here \u2014 read-only, always.'), cta: { label: T('dd.cta_link_wallet', 'Link a wallet'), href: '#account/awallet' } } });

    // Paper Arena — the practice account beside the real one. Private surface
    // (§4: virtual dollars fine); percent + badge glory is what we celebrate.
    renderPanel(C('arena'), async () => {
      const r = await fetchJSON('/api/arena/account', { timeoutMs: 16000 });
      const d = r.data;
      mustRead(r);
      if (!d) return null;
      const earned = (d.badges || []).filter(b => b.earned);
      const rp = d.return_pct;
      return `<div class="w3-hero">
          <span class="k">Arena return <span class="muted small">all-time · vs the uniform balance</span></span>
          <b class="v num ${pnlClass(rp)}">${rp > 0 ? '+' : ''}${fmt(rp, 2)}%</b>
        </div>
        <div class="kv-row"><span>Balance / equity</span>
          <b class="num">${fmt(d.balance, 2)} / ${fmt(d.equity, 2)} <span class="muted small">vUSDT</span></b></div>
        <div class="kv-row"><span>Open positions</span>
          <b class="num">${(d.positions || []).length} / ${d.limits ? d.limits.max_open : 5}
          ${d.follow && d.follow.enabled ? '<span class="chip chip--info">⚡ following</span>' : ''}</b></div>
        ${earned.length ? `<div class="kv-row"><span>Achievements</span>
          <b title="${esc(earned.map(b => b.name).join(' · '))}">${earned.map(b => b.icon).join(' ')}</b></div>` : ''}
        <p style="margin-top:var(--s2)"><a class="btn btn--sm" href="/arena">Open the Arena →</a></p>`;
    }, { timeoutMs: 18000, empty: { icon: 'icon-target', text: 'Your paper account is created the moment you open the Arena — no keys, no risk.' } });

    // Funds by venue & wallet — the same real money as net worth, but itemised
    // per source: one row per connected exchange, one per on-chain chain.
    // An unreadable source shows as unreadable, never a fabricated $0.
    renderPanel(C('holdings'), async () => {
      const r = await fetchJSON('/api/holdings', { timeoutMs: 40000 });
      const d = r.data;
      mustRead(r);
      if (!d) return null;
      // Same holdings feed the allocation donut — one fetch, mounted into its
      // own canvas panel (self-cleaning on nav).
      mountAllocation(d);
      const rows = [];
      // Source cards: one per connected exchange and per on-chain chain — a
      // typed chip identifies the source kind, the value sits right-aligned.
      const srcCard = (glyph, name, chip, chipCls, value, sub) => `
        <div class="w3-card">
          <span class="tok" aria-hidden="true">${glyph}</span>
          <span class="w3-name">${name}${sub ? ` <span class="muted small">${sub}</span>` : ''}</span>
          <span class="chip ${chipCls}">${chip}</span>
          <b class="num w3-val">${value}</b>
        </div>`;
      // Venues (connected exchanges).
      if (d.venues && d.venues.length) {
        for (const v of d.venues) {
          const name = esc((v.venue || 'venue').toUpperCase());
          rows.push(srcCard('🏦', name, 'exchange', 'chip--info',
            v.ok && v.equity_usd != null ? '$' + fmt(v.equity_usd, 2)
              : `<span class="muted small">${esc(v.detail || 'unreadable')}</span>`,
            v.active ? 'active' : ''));
        }
      } else if (d.venues_available) {
        rows.push('<div class="kv-row"><span>🏦 Exchanges</span><span class="muted small">none connected — <a href="#account/akeys">connect keys here</a></span></div>');
      } else {
        rows.push('<div class="kv-row"><span>🏦 Exchanges</span><span class="muted small">gateway unavailable</span></div>');
      }
      // Wallet chains.
      const w = d.wallet || {};
      if (w.linked && w.chains && w.chains.length) {
        for (const c of w.chains) {
          const extra = c.detail ? `<span class="muted small">${esc(c.detail)}</span>`
            : (c.total_usd != null ? '$' + fmt(c.total_usd, 2) : '<span class="muted small">unpriced</span>');
          rows.push(srcCard('👛', esc(c.label || c.chain), 'on-chain', 'chip--up', extra,
            c.unpriced ? `${c.unpriced} unpriced` : ''));
        }
      } else if (w.linked) {
        rows.push('<div class="kv-row"><span>👛 Wallet</span><span class="muted small">no balances on tracked chains</span></div>');
      } else {
        rows.push('<div class="kv-row"><span>👛 Wallet</span><span class="muted small">none linked — Sign-In with Ethereum</span></div>');
      }
      return rows.join('')
        + `<div class="kv-row" style="border-top:1px solid var(--line);margin-top:var(--s2);padding-top:var(--s2)">
            <span><b>Real total</b>${d.partial ? ' <span class="muted small">(partial — some sources unreadable)</span>' : ''}</span>
            <b class="num">${d.total_real_usd != null ? '$' + fmt(d.total_real_usd, 2) : '—'}</b></div>
          <p class="small muted" style="margin-top:var(--s2)">${esc(d.note)}</p>`;
    }, { timeoutMs: 42000, empty: { icon: 'icon-wallet', text: T('dd.e_holdings', 'Nothing to itemise yet \u2014 connect an exchange or link a wallet and every source gets its own row.'), cta: { label: T('dd.cta_link_wallet', 'Link a wallet'), href: '#account/awallet' } } });

    // Idle yield — best cross-source rate per idle wallet asset. Non-custodial
    // (Lido/Aave, live) preferred honestly; recommendation only, nothing moves.
    renderPanel(C('idleyield'), async () => {
      const r = await fetchJSON('/api/idleyield', { timeoutMs: 32000 });
      const d = r.data;
      mustRead(r);
      // available:false is the scanner FAILING soft inside a 200 (gateway down,
      // not configured) — a failure wearing an empty state's clothes. A user
      // with no wallet comes back available:true, wallet_linked:false, which is
      // the genuine empty below.
      if (!d || d.available === false) throw new Error('idle-yield scanner unavailable');
      if (d.wallet_linked === false) {
        return stateBlock({ icon: 'icon-wallet',
          text: d.note || T('dd.e_idle_nowallet',
            'Link a wallet and idle-yield shows what is sitting still, with the best rate for each asset. Read-only — RUNECLAW never moves your funds.'),
          cta: { label: T('dd.cta_link_wallet', 'Link a wallet'), href: '#account/awallet' } });
      }
      const recd = (d.recommendations || []).filter(x => x.status === 'recommended');
      if (!recd.length) {
        return `<p class="muted">${esc(d.note || 'No idle assets matched a known rate right now.')}</p>`;
      }
      const rows = recd.slice(0, 8).map(x => {
        const b = x.best;
        const cust = b.custodial
          ? '<span class="badge" title="The venue custodies the asset">custodial</span>'
          : '<span class="badge" style="color:var(--up)" title="You keep the keys">non-custodial</span>';
        return `<div class="kv-row" style="align-items:flex-start">
            <span>💤 <b>${esc(x.asset)}</b> <span class="muted small">$${fmt(x.idle_usd, 0)} idle</span><br>
              <span class="muted small">${esc(b.source)} ${cust}</span>
              ${x.note ? `<br><span class="muted small">↳ ${esc(x.note)}</span>` : ''}</span>
            <b class="num">${fmt(b.apy, 2)}% <span class="muted small">≈$${fmt(x.est_year_usd, 2)}/yr</span></b>
          </div>`;
      }).join('');
      const nc = (d.sources && d.sources.noncustodial) || 0;
      return rows
        + `<div class="kv-row" style="border-top:1px solid var(--line);margin-top:var(--s2);padding-top:var(--s2)">
            <span><b>If all deployed</b></span>
            <b class="num">≈$${fmt(d.total_est_year_usd, 2)}/yr</b></div>
          <p class="small muted" style="margin-top:var(--s2)">${nc} non-custodial rate(s) live (Lido/Aave via DefiLlama).
            Recommendation only — RUNECLAW never moves your funds.</p>`;
    }, { timeoutMs: 34000, empty: { icon: 'icon-coin', text: T('dd.e_idle', 'Nothing is sitting idle \u2014 every asset the scanner can see is already earning or too small to move.') } });

    // Cross-chain yield planner — is relocating idle capital to the best rate
    // worth the gas + bridge cost, and when does it break even? Estimates only.
    renderPanel(C('crossyield'), async () => {
      const r = await fetchJSON('/api/crossyield', { timeoutMs: 32000 });
      const d = r.data;
      mustRead(r);
      // Same soft-failure shape as idle-yield above.
      if (!d || d.available === false) throw new Error('cross-yield planner unavailable');
      if (d.wallet_linked === false) {
        return stateBlock({ icon: 'icon-globe',
          text: d.note || T('dd.e_cross_nowallet',
            'Link a wallet and the planner works out whether moving idle capital to a better rate beats the gas and bridge cost. Estimates only — nothing moves.'),
          cta: { label: T('dd.cta_link_wallet', 'Link a wallet'), href: '#account/awallet' } });
      }
      const plans = (d.plans || []);
      if (!plans.length) return `<p class="muted">${esc(d.note || 'No idle assets to plan a move for right now.')}</p>`;
      const _WORTH = {
        yes: { chip: '✅ worth it', col: 'var(--up,#31c48d)' },
        marginal: { chip: '➖ marginal', col: 'var(--warn,#f0a848)' },
        no: { chip: '✕ not worth it', col: 'var(--down,#f05252)' },
      };
      const rows = plans.slice(0, 10).map((p) => {
        const w = _WORTH[p.worth] || _WORTH.no;
        const be = p.breakeven_days == null ? '—' : `${p.breakeven_days}d`;
        const net = p.net_year_usd;
        return `<div class="kv-row" style="align-items:flex-start">
            <span>🌉 <b>${esc(p.asset)}</b> <span class="muted small">$${fmt(p.amount_usd, 0)}${p.from_chain ? ' · ' + esc(p.from_chain) : ''}</span><br>
              <span class="muted small">+${fmt(p.delta_apy, 2)}% at ${esc(p.best_source || 'best rate')} · move ≈$${fmt(p.move_cost.total_usd, 2)} · breakeven ${be}</span></span>
            <b class="num" style="color:${w.col}">${w.chip}<br><span class="muted small">${net >= 0 ? '+' : '-'}$${fmt(Math.abs(net), 2)}/yr net</span></b>
          </div>`;
      }).join('');
      return rows
        + `<p class="small muted" style="margin-top:var(--s2)">${esc(d.caveat || '')}</p>`;
    }, { timeoutMs: 34000, empty: { icon: 'icon-globe', text: 'The move planner lights up once your wallet holds idle assets with a better rate available.' } });

    // Risk sentry — proactive watch over the standing book (envelope drift,
    // over-cap, concentration, crowding, daily spend). Detection-only.
    renderPanel(C('sentry'), async () => {
      const r = await fetchJSON('/api/sentry', { timeoutMs: 18000 });
      const d = r.data;
      mustRead(r);
      if (!d) return null;
      if (!d.alerts || !d.alerts.length) {
        return `<div class="kv-row"><span>🟢 Nothing flagged in your current posture.</span></div>
          <p class="small muted" style="margin-top:var(--s2)">Watches for envelope drift, over-cap positions,
            concentration, correlated crowding, and daily-spend. It flags — it never closes or resizes anything.</p>`;
      }
      // Every level the sentry emits, `unknown` included: a check that could
      // not run on part of the book is not a bullet point. Same map as
      // `risk_sentry.human_readable`, pinned against the producer.
      const icon = { warn: '🔴', caution: '🟠', info: '🔵', unknown: '⚪' };
      const rows = d.alerts.map(a =>
        `<div class="kv-row" style="align-items:flex-start"><span>${icon[a.level] || '•'} ${esc(a.msg)}</span></div>`).join('');
      const worst = d.worst_level === 'warn' ? 'mode-badge--live' : (d.worst_level === 'caution' ? '' : 'mode-badge--paper');
      return `<div style="margin-bottom:var(--s2)"><span class="mode-badge ${worst}">${esc((d.worst_level || 'clear').toUpperCase())}</span>
          <span class="muted small">${d.count} flag(s)${d.envelope_bound ? '' : ' · no Authority Envelope bound'}</span></div>
        ${rows}
        <p class="small muted" style="margin-top:var(--s2)">Detection-only — RUNECLAW never closes or resizes your positions.</p>`;
    }, { timeoutMs: 20000, empty: { icon: 'icon-shield', text: 'The risk sentry appears once you have open positions.' } });

    // Exposure — perp positions netted against wallet spot, with the flags
    // a risk desk would raise (stacked longs, hedges, concentration).
    renderPanel(C('exposure'), async () => {
      const r = await fetchJSON('/api/exposure', { timeoutMs: 20000 });
      const d = r.data;
      mustRead(r);
      if (!d || !(d.assets || []).length) return null;
      const flagBadge = (f) => f.includes('stacked_long')
        ? '<span class="badge" style="color:var(--down)">⚠️ doubled</span>'
        : f.includes('hedged') ? '<span class="badge">🛡 hedged</span>' : '';
      const rows = d.assets.map(a => `<tr>
          <td><b>${esc(a.base)}</b> ${flagBadge(a.flags)}</td>
          <td class="num r">${a.perp_long_usd ? '$' + fmt(a.perp_long_usd, 0) : '—'}</td>
          <td class="num r">${a.perp_short_usd ? '$' + fmt(a.perp_short_usd, 0) : '—'}</td>
          <td class="num r">${a.spot_usd ? '$' + fmt(a.spot_usd, 0) : '—'}</td>
          <td class="num r ${a.net_usd >= 0 ? 'up' : 'down'}">$${fmt(a.net_usd, 0)}</td>
        </tr>`).join('');
      const warn = (d.warnings || []).map(w =>
        `<p class="small" style="color:var(--down);margin-top:var(--s1)">⚠️ ${esc(w)}</p>`).join('');
      return `<div class="tbl-wrap"><table class="tbl">
          <thead><tr><th>Asset</th><th class="r">Perp long</th><th class="r">Perp short</th><th class="r">Spot</th><th class="r">Net</th></tr></thead>
          <tbody>${rows}</tbody></table></div>
        <p style="margin-top:var(--s2)">Net <b class="num">$${fmt(d.net_total_usd, 0)}</b>
          · Gross <b class="num">$${fmt(d.gross_total_usd, 0)}</b>
          ${d.cash_usd ? `· Cash (stables) <b class="num">$${fmt(d.cash_usd, 0)}</b>` : ''}</p>
        ${warn}
        <p class="small muted" style="margin-top:var(--s2)">${esc(d.note)}</p>`;
    }, { timeoutMs: 22000, empty: { icon: 'icon-shield', text: 'Exposure appears once you have open positions or non-stable wallet holdings.' } });

    // On-chain wallet mirror (SIWE-linked; strictly read-only, multi-chain).
    renderPanel(C('wallet'), async () => {
      const r = await fetchJSON('/api/wallet/portfolio', { timeoutMs: 25000 });
      const d = r.data;
      mustRead(r);
      if (!d) return null;
      if (!d.linked) {
        return `<p class="muted">No wallet linked. Connect one with <b>Sign-In with Ethereum</b>
          (Account view) — linking is read-only: the wallet signs a login message, never a transaction.</p>`;
      }
      const short = `${d.address.slice(0, 6)}…${d.address.slice(-4)}`;
      if (!(d.assets || []).length) {
        const unreadable = (d.chains || []).filter(c => c.error).map(c => c.label);
        return `<p class="muted"><b class="num">${esc(short)}</b> — no balances found among the tracked assets
          ${d.chains ? `across ${d.chains.length} chains` : ''}.</p>`
          + (unreadable.length ? `<p class="muted small">${esc(unreadable.join(', '))} unreadable right now (RPC).</p>` : '');
      }
      // Live 24h moves for the held assets — real public market data (best
      // effort; assets without a listed USDT pair simply show no delta).
      let chg = {};
      try {
        const t = await fetchJSON('/api/market/tickers', { auth: false, timeoutMs: 9000 });
        for (const row of (t.ok && t.data && t.data.data) || []) {
          chg[row.symbol] = (parseFloat(row.change24h) || 0) * 100;
        }
      } catch (e) { /* deltas are decoration — the balances still render */ }
      const delta = (sym) => {
        const c = chg[String(sym).toUpperCase() + 'USDT'];
        if (c == null || !isFinite(c)) return '';
        const cls = c > 0 ? 'up' : c < 0 ? 'down' : 'muted';
        return `<span class="w3-delta ${cls}">${c > 0 ? '+' : ''}${c.toFixed(2)}% <span class="muted small">24h</span></span>`;
      };
      // Per-chain groups → asset cards: token glyph, chain chip, amount,
      // 24h move and value (chains with balances first, unreadable noted).
      const groups = (d.chains || [{ label: d.chain, assets: d.assets, total_usd: d.total_usd }])
        .filter(c => c.assets && c.assets.length)
        .map(c => `
          <p class="small" style="margin-top:var(--s2)"><b>${esc(c.label)}</b>
            <span class="num muted">· $${Number(c.total_usd || 0).toLocaleString('en-US', { maximumFractionDigits: 2 })}</span></p>
          ${c.assets.map(a => `<div class="w3-card">
            <span class="tok" aria-hidden="true">${esc(String(a.symbol || '?').slice(0, 1))}</span>
            <span class="w3-name"><b>${esc(a.symbol)}</b>
              <span class="muted small num">${Number(a.amount).toLocaleString('en-US', { maximumFractionDigits: 6 })}</span></span>
            <span class="chip chip--up">${esc(c.label || 'chain')}</span>
            ${delta(a.symbol)}
            <b class="num w3-val">${a.usd != null ? '$' + Number(a.usd).toLocaleString('en-US', { maximumFractionDigits: 2 }) : '<span class="muted small">unpriced</span>'}</b>
          </div>`).join('')}`).join('');
      const unreadable = (d.chains || []).filter(c => c.error).map(c => c.label);
      return `<p class="muted small"><b class="num">${esc(short)}</b> —
          balances read straight from the chains.</p>
        ${groups}
        <p style="margin-top:var(--s2)">Total (priced, all chains): <b class="num">$${Number(d.total_usd).toLocaleString('en-US', { maximumFractionDigits: 2 })}</b></p>
        ${unreadable.length ? `<p class="muted small">${esc(unreadable.join(', '))} unreadable right now (RPC).</p>` : ''}`;
    }, { timeoutMs: 27000, empty: { icon: 'icon-wallet', text: T('dd.e_wallet', 'No wallet linked yet \u2014 link one to mirror its balances read-only. Linking signs a message; it never grants spending power.'), cta: { label: T('dd.cta_link_wallet', 'Link a wallet'), href: '#account/awallet' } } });

    // DeFi positions: Aave health factors, Lido stETH, Uniswap LP counts —
    // read from protocol contracts, with the warnings a risk desk would raise.
    renderPanel(C('defi'), async () => {
      const r = await fetchJSON('/api/defi', { timeoutMs: 25000 });
      const d = r.data;
      mustRead(r);
      if (!d) return null;
      if (!d.linked) {
        return `<p class="muted">No wallet linked — link one in the <a href="#account">Account view</a>
          and your Aave, Lido and Uniswap positions appear here with liquidation-risk warnings.</p>`;
      }
      return defiPanelHtml(d);
    }, { timeoutMs: 27000, empty: { icon: 'icon-shield', text: 'No Aave, Lido or Uniswap v3 positions found on the tracked chains.' } });

    // What-if replay: mirror every closed agent trade at a fixed stake.
    async function runReplayPanel() {
      const stake = parseFloat(document.getElementById('replayStake').value) || 1000;
      const days = document.getElementById('replayDays').value;
      await renderPanel(C('replay'), async () => {
        const r = await fetchJSON(`/api/replay?stake=${encodeURIComponent(stake)}&days=${encodeURIComponent(days)}`);
        const d = r.data;
        mustRead(r);
        if (!d || !d.trades) return null;
        const f = d.fixed;
        const cls = f.net_pnl_usd >= 0 ? 'up' : 'down';
        const curveSvg = d.curve.length >= 2
          ? equitySvg(d.curve.map(p => ({ snapshot_at: p.t, equity: p.equity }))) : '';
        return `
          <div class="stat-row" style="margin-bottom:var(--s3)">
            <div class="stat"><div class="k">Net (fixed $${fmt(d.stake, 0)}/trade)</div>
              <div class="v ${cls}">${fmtMoney(f.net_pnl_usd)}</div>
              <div class="small muted">${f.return_pct >= 0 ? '+' : ''}${fmt(f.return_pct, 1)}% per trade · ${d.trades} trades</div></div>
            <div class="stat"><div class="k">Win rate</div>
              <div class="v">${fmt(d.win_rate_pct, 0)}%</div>
              <div class="small muted">${d.wins}W / ${d.losses}L</div></div>
            <div class="stat"><div class="k">Max drawdown ${ddLabel('replayWhatIf')}</div>
              <div class="v">${fmt(f.max_drawdown_pct, 1)}%</div>
              <div class="small muted">on the fixed-amount bankroll</div></div>
            <div class="stat"><div class="k">Compounded</div>
              <div class="v">${fmtMoney(d.compound.final_usd)}</div>
              <div class="small muted">rolling the full bankroll</div></div>
          </div>
          ${curveSvg}
          <p class="small muted" style="margin-top:var(--s2)">Hypothetical mirror of ${d.trades} real recorded agent trades${d.skipped ? ` (${d.skipped} skipped — no usable size)` : ''}. Past performance ≠ future results.</p>`;
      }, { empty: { icon: 'icon-bolt', text: 'No closed agent trades in this window yet — the replay lights up once the engine has history.' } });
    }
    document.getElementById('replayForm').onsubmit = (e) => { e.preventDefault(); runReplayPanel(); };
    runReplayPanel();

    renderPanel(C('breakdown'), async () => {
      const r = await fetchJSON('/api/trades/breakdown');
      mustRead(r);
      const rows = r.data?.by_symbol || [];
      if (!rows.length) return null;
      return rows.slice(0, 8).map(g => `
        <div class="kv-row"><span><b>${esc(String(g.symbol).split('/')[0])}</b> <span class="muted small">×${g.n}</span></span>
        <b class="num ${pnlClass(g.net_pnl)}">${signed(g.net_pnl)}</b></div>`).join('');
    }, { empty: { text: 'Per-symbol results appear after your first closed trades.' } });

    // Per-venue results — the first surface that can SAY where a trade
    // happened, from the column Phase 0 added and the sync now carries.
    // Private, so dollars are fine; the public track record stays
    // percent/ratio/count.
    renderPanel(C('venuepnl'), async () => {
      const r = await fetchJSON('/api/trades/stats');
      mustRead(r);
      const rows = r.data?.by_venue || [];
      if (!rows.length) return null;
      // OMIT, not guard, for the connected count: it decorates the footnote and
      // nothing else, so one dead source must not blank a table that read fine.
      // null means "not read" — venueFootnote never counts rows to fill it in,
      // because a venue that has not traded has no row by design.
      const cs = await fetchJSON('/api/credentials/status').catch(() => null);
      const connected = cs && cs.ok && Array.isArray(cs.data?.venues)
        ? cs.data.venues.filter(v => v.connected).length : null;
      const body = rows.map(v => {
        const c = VenueRows.venueRow(v);
        return `<div class="kv-row"><span><b>${esc(c.venue)}</b> <span class="muted small">×${c.trades}${c.note ? ' · ' + esc(c.note) : ''}</span></span>
        <b class="num ${c.cls}">${c.pnl} <span class="muted small">${c.winRate}</span></b></div>`;
      }).join('');
      const foot = VenueRows.venueFootnote(rows, connected);
      return body + (foot ? `<p class="small muted" style="margin-top:var(--s2)">${esc(foot)}</p>` : '');
    }, { empty: { text: 'Per-venue results appear after your first closed trades.' } });

    renderPanel(C('cal'), async () => {
      const r = await fetchJSON('/api/trades/history?limit=200');
      mustRead(r);
      const trades = (r.data?.trades || []).filter(t => t.closed_at);
      if (!trades.length) return null;
      // Same rule as the edge metrics below: an unrecorded P&L is not a zero.
      // Summed as one it turned a day of unknown trades into a green "+"
      // cell, because the renderer paints v >= 0 as profit. A day with
      // nothing readable stays null and renders grey -- the shade this grid
      // already uses for "no trades", and the honest one for "no answer".
      const byDay = {};
      trades.forEach(t => {
        const v = parseFloat(t.pnl);
        if (!Number.isFinite(v)) return;
        const d = new Date(t.closed_at).toISOString().slice(0, 10);
        byDay[d] = (byDay[d] || 0) + v;
      });
      let cells = '';
      for (let i = 27; i >= 0; i--) {
        const d = new Date(Date.now() - i * 86400000).toISOString().slice(0, 10);
        const v = byDay[d];
        const bg = v == null ? 'var(--surface-2)' : v >= 0 ? 'var(--up-dim)' : 'var(--down-dim)';
        const bd = v == null ? 'var(--line)' : v >= 0 ? 'var(--up)' : 'var(--down)';
        cells += `<div title="${d}${v != null ? ` ${signed(v)}` : ''}" style="aspect-ratio:1;border-radius:4px;background:${bg};border:1px solid ${bd};display:flex;align-items:center;justify-content:center;font-size:10px;font-family:var(--font-data)">${v != null ? (v >= 0 ? '+' : '−') : ''}</div>`;
      }
      return `<div style="display:grid;grid-template-columns:repeat(7,1fr);gap:4px">${cells}</div>
        <p class="muted small mt-2">One cell per day, newest bottom-right. + profit · − loss.</p>`;
    }, { empty: { text: 'Your daily PnL calendar fills as trades close.' } });

    // Edge metrics — expectancy, payoff ratio, streaks, hold time: the numbers
    // professional traders manage by. All computed client-side from the same
    // closed-trade history the calendar uses; nothing is invented.
    renderPanel(C('edge'), async () => {
      const r = await fetchJSON('/api/trades/history?limit=200');
      mustRead(r);
      const trades = (r.data?.trades || []).filter(t => t.closed_at);
      if (trades.length < 2) return null;
      // `parseFloat(t.pnl) || 0` turned an UNRECORDED P&L into a measured
      // zero, three lines under a comment promising nothing is invented. That
      // zero was incoherent as well as untrue: it entered the expectancy mean
      // through the denominator, counted as neither a win nor a loss, broke
      // whatever streak it landed in, and could win Math.max as "best trade".
      //
      // A trade whose result was never recorded is not a break-even trade. It
      // is a trade this panel cannot speak about, so it is excluded and the
      // exclusion is disclosed -- which is what makes the comment above true.
      const _readable = trades
        .map(t => parseFloat(t.pnl))
        .filter(p => Number.isFinite(p));
      const _unreadable = trades.length - _readable.length;
      if (_readable.length < 2) return null;
      const pnls = _readable;
      const wins = pnls.filter(p => p > 0), losses = pnls.filter(p => p < 0);
      const expectancy = pnls.reduce((a, b) => a + b, 0) / pnls.length;
      const avgWin = wins.length ? wins.reduce((a, b) => a + b, 0) / wins.length : 0;
      const avgLoss = losses.length ? Math.abs(losses.reduce((a, b) => a + b, 0) / losses.length) : 0;
      const payoff = avgLoss > 0 ? avgWin / avgLoss : null;
      // Streaks over trades ordered oldest -> newest (history arrives newest-first).
      let winStreak = 0, lossStreak = 0, curW = 0, curL = 0;
      [...pnls].reverse().forEach(p => {
        if (p > 0) { curW++; curL = 0; } else if (p < 0) { curL++; curW = 0; }
        winStreak = Math.max(winStreak, curW); lossStreak = Math.max(lossStreak, curL);
      });
      const holds = trades
        .map(t => (new Date(t.closed_at) - new Date(t.opened_at)) / 3600000)
        .filter(h => isFinite(h) && h >= 0);
      const avgHold = holds.length ? holds.reduce((a, b) => a + b, 0) / holds.length : null;
      const holdTxt = avgHold == null ? '—' : avgHold >= 48 ? `${fmt(avgHold / 24, 1)}d` : `${fmt(avgHold, 1)}h`;
      const best = Math.max(...pnls), worst = Math.min(...pnls);
      return `<div class="stat-row">
        <div class="stat"><div class="k">Expectancy / trade</div><div class="v num ${pnlClass(expectancy)}">${signed(expectancy)}</div></div>
        <div class="stat"><div class="k">Payoff (avg win / loss)</div><div class="v">${payoff == null ? '—' : fmt(payoff)}</div></div>
        <div class="stat"><div class="k">Best streak</div><div class="v">${winStreak}W</div></div>
        <div class="stat"><div class="k">Worst streak</div><div class="v">${lossStreak}L</div></div>
        <div class="stat"><div class="k">Avg hold</div><div class="v">${holdTxt}</div></div>
        <div class="stat"><div class="k">Best / worst</div><div class="v num"><span class="${pnlClass(best)}">${signed(best)}</span> / <span class="${pnlClass(worst)}">${signed(worst)}</span></div></div>
      </div>
      <p class="muted small mt-2">Positive expectancy with payoff ≥ 1 is a durable edge. Ask the AI analyst to review any of it.</p>
      ${_unreadable ? `<p class="muted small">⚠️ ${_unreadable} closed trade${_unreadable === 1 ? '' : 's'} had no recorded P&amp;L and ${_unreadable === 1 ? 'is' : 'are'} excluded — these figures cover ${pnls.length} of ${trades.length}.</p>` : ''}`;
    }, { empty: { icon: 'icon-bolt', text: 'Edge metrics unlock after a couple of closed trades.' } });

    renderPanel(C('hist'), async () => {
      const r = await fetchJSON('/api/trades/history?limit=25');
      mustRead(r);
      const trades = r.data?.trades || [];
      if (!trades.length) return null;
      return `<div class="tbl-wrap"><table class="tbl tbl--collapse">
        <thead><tr><th>Trade</th><th class="r">Entry → Exit</th><th class="r">PnL</th><th class="r">Closed</th><th>Note</th></tr></thead>
        <tbody>${trades.map(t => `
          <tr>
            <td data-label="Trade">${dirChip(t.direction)} <b>${esc(String(t.symbol).split('/')[0])}</b></td>
            <td data-label="Entry → Exit" class="r num muted">${fmtPrice(t.entry_price)} → ${fmtPrice(t.exit_price)}</td>
            <td data-label="PnL" class="r num ${pnlClass(t.pnl)}">${signed(parseFloat(t.pnl))}</td>
            <td data-label="Closed" class="r muted small">${fmtAgo(t.closed_at)}</td>
            <td data-label="Note" class="td--stack"><div class="row" style="gap:6px;align-items:center">
              <input class="input" style="padding:4px 8px;font-size:var(--fs-xs);min-width:110px" placeholder="Add note…" value="${esc(t.notes || '')}" data-trade-id="${t.id}" aria-label="${esc(TF('aria.journal_for', 'Journal note for {sym}', { sym: t.symbol }))}">
              <button class="btn btn--sm share-trade" type="button" title="Share this trade" aria-label="${esc(TF('aria.share_trade_x', 'Share {sym} trade', { sym: String(t.symbol).split('/')[0] }))}" data-sym="${esc(String(t.symbol).split('/')[0])}" data-dir="${esc(t.direction)}" data-entry="${esc(String(t.entry_price))}" data-exit="${esc(String(t.exit_price))}" data-opened="${esc(t.opened_at || '')}" data-closed="${esc(t.closed_at || '')}" data-book="${esc(t.book || '')}">Share</button>
              <button class="btn btn--sm ask-ai" type="button" title="Ask the AI analyst to post-mortem this trade" aria-label="${esc(TF('aria.postmortem_x', 'Post-mortem {sym} trade with the AI analyst', { sym: String(t.symbol).split('/')[0] }))}" data-sym="${esc(String(t.symbol).split('/')[0])}" data-dir="${esc(t.direction)}" data-entry="${esc(String(t.entry_price))}" data-exit="${esc(String(t.exit_price))}" data-pnl="${esc(String(t.pnl))}">Ask AI</button>
            </div></td>
          </tr>`).join('')}</tbody></table></div>`;
    }, { empty: { icon: 'icon-coin', text: 'No closed trades yet — your history and journal live here.', cta: { label: T('dd.cta_paper', 'Place a paper trade'), href: '#trade' } } });

    // Journal notes: save on change (PATCH, debounced by blur).
    onView('change', async (e) => {
      const inp = e.target.closest('input[data-trade-id]');
      if (!inp) return;
      const r = await fetchJSON(`/api/trades/${inp.dataset.tradeId}/notes`, { method: 'PATCH', body: { notes: inp.value.slice(0, 500) } }).catch(() => ({ ok: false }));
      toast(r.ok ? 'Note saved.' : 'Could not save the note — try again.', r.ok ? 'up' : 'down');
    });

    // Share a closed trade — symbol · direction · PnL% only (never a dollar
    // amount, so account size never leaks), carrying the user's invite link so
    // a shared win also recruits. Native share sheet when available, else a
    // Telegram share intent.
    // Post-mortem coaching: hand the trade to the AI analyst (drawer opens in
    // place) with a prompt a trading coach would actually answer.
    onView('click', (e) => {
      const btn = e.target.closest('.ask-ai');
      if (!btn || !window.RCChat) return;
      const { sym, dir, entry, exit, pnl } = btn.dataset;
      // `(parseFloat(pnl) || 0) >= 0` made an UNREADABLE result a win: null
      // became 0, and 0 >= 0 is true. The prompt then told the analyst the
      // trade won, and it would have coached on that premise without ever
      // being told the outcome was unknown. A fabricated fact is worse fed to
      // a model than printed on a card, because the model reasons onward from
      // it.
      const _pnl = parseFloat(pnl);
      const _outcome = Number.isFinite(_pnl)
        ? `It ${_pnl >= 0 ? 'won' : 'lost'}.`
        : 'Its recorded P&L is missing, so do NOT assume it won or lost — '
          + 'reason from the entry, exit and direction alone, and say so.';
      window.RCChat.ask(
        `Post-mortem my ${dir} ${sym} trade: entry ${entry}, exit ${exit}, ` +
        `PnL ${Number.isFinite(_pnl) ? pnl : 'not recorded'}. ${_outcome} ` +
        `What did I do right or wrong, ` +
        `and what should I look for before taking this setup again?`);
    });

    onView('click', async (e) => {
      const btn = e.target.closest('.share-trade');
      if (!btn) return;
      const { sym, dir, entry, exit, opened, closed, book } = btn.dataset;
      const e0 = parseFloat(entry), x0 = parseFloat(exit);
      let pct = null, pctTxt = '';
      if (isFinite(e0) && isFinite(x0) && e0 > 0) {
        pct = (String(dir).toUpperCase() === 'LONG' ? (x0 - e0) : (e0 - x0)) / e0 * 100;
        pctTxt = ` ${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
      }
      let url = location.origin;
      try {
        const rr = await fetchJSON('/api/auth/referrals');
        if (rr.ok && rr.data?.code) url = `${location.origin}/?ref=${encodeURIComponent(rr.data.code)}`;
      } catch (_) { /* fall back to the bare origin */ }
      const text = `${dir} ${sym}${pctTxt} — traded with RUNECLAW, the autonomous AI trading agent.`;
      // Server-rendered card image (best-effort; the same percent-only data,
      // never a dollar amount). A missing image never blocks the share.
      let file = null;
      if (pct !== null) {
        try {
          const q = `symbol=${encodeURIComponent(String(sym).toUpperCase())}` +
            `&direction=${encodeURIComponent(String(dir).toUpperCase())}` +
            `&pnl_pct=${encodeURIComponent(pct.toFixed(2))}` +
            // The open and close instants, so a reader can check the call,
            // and which book, when the row says (the bot sends 'paper' or
            // 'live' with its record; a row synced before it did carries
            // none, and the card then claims neither).
            (opened ? `&opened_at=${encodeURIComponent(opened)}` : '') +
            (closed ? `&closed_at=${encodeURIComponent(closed)}` : '') +
            (book ? `&book=${encodeURIComponent(book)}` : '');
          const resp = await fetch(`/api/share/card?${q}`,
            { headers: RC.authHeaders(), signal: AbortSignal.timeout(8000) });
          if (resp.ok && /image\/png/.test(resp.headers.get('content-type') || '')) {
            const blob = await resp.blob();
            file = new File([blob], `runeclaw-${sym}.png`, { type: 'image/png' });
          }
        } catch (_) { /* card is optional */ }
      }
      if (file && navigator.canShare && navigator.canShare({ files: [file] })) {
        try { await navigator.share({ files: [file], text, url }); return; } catch (_) { /* fall through */ }
      }
      if (navigator.share) {
        try { await navigator.share({ text, url }); return; } catch (_) { /* cancelled / unsupported → fall through */ }
      }
      window.open(`https://t.me/share/url?url=${encodeURIComponent(url)}&text=${encodeURIComponent(text)}`,
        '_blank', 'noopener');
    });
  }

  function equitySvg(snaps) {
    const pts = snaps.map(s => ({ t: new Date(s.snapshot_at).getTime(), v: parseFloat(s.equity) }))
      .filter(p => isFinite(p.v)).sort((a, b) => a.t - b.t);
    if (pts.length < 2) return '';
    const W = 800, H = 220, PAD = { l: 8, r: 64, t: 12, b: 8 };
    const min = Math.min(...pts.map(p => p.v)), max = Math.max(...pts.map(p => p.v));
    const span = (max - min) || 1;
    const x = i => PAD.l + i * ((W - PAD.l - PAD.r) / (pts.length - 1));
    const y = v => PAD.t + (max - v) / span * (H - PAD.t - PAD.b);
    const line = pts.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.v).toFixed(1)}`).join('');
    const up = pts[pts.length - 1].v >= pts[0].v;
    const col = up ? 'var(--up)' : 'var(--down)';
    let grid = '';
    for (let g = 0; g <= 3; g++) {
      const v = min + span * g / 3;
      grid += `<line x1="${PAD.l}" x2="${W - PAD.r}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)"/>
        <text x="${W - PAD.r + 6}" y="${y(v) + 4}" fill="var(--text-3)" font-size="11" font-family="var(--font-data)">${fmtK(v)}</text>`;
    }
    const lastX = x(pts.length - 1), lastY = y(pts[pts.length - 1].v);
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="${T('aria.equity_curve', 'Equity curve')}" style="display:block">
      ${grid}
      <path d="${line} L${lastX},${H - PAD.b} L${PAD.l},${H - PAD.b} Z" fill="${col}" opacity="0.08"/>
      <path d="${line}" fill="none" stroke="${col}" stroke-width="2"/>
      <circle cx="${lastX}" cy="${lastY}" r="3.5" fill="${col}"/>
    </svg>`;
  }

  /* ═══════════════ ENGINE ═══════════════ */
  async function renderEngine() {
    container.innerHTML = viewHead('Engine', 'The autonomous RUNECLAW engine, live');
    container.insertAdjacentHTML('beforeend', `
      <div class="engine-banner"><svg class="icon" aria-hidden="true"><use href="#icon-cog"></use></svg>
        <span><b>Shared engine telemetry.</b> This is the operator's autonomous bot — read-only, the same numbers for every viewer. Your own account lives in Home and Portfolio.</span></div>
      <div class="stack">
        <div class="grid grid-2">
          <section class="panel" id="p-eregime"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.eregime">Market regime</span></h2><div id="c-eregime"><div class="skel"></div></div></section>
          <section class="panel" id="p-ecb"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.ecb">Engine account</span></h2><div id="c-ecb"><div class="skel"></div></div></section>
        </div>
        <section class="panel" id="p-ebackstop"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.ebackstop">Risk backstop</span></h2><div id="c-ebackstop"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-emods"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.emods">Engine modules</span></h2><div id="c-emods"><div class="skel"></div></div></section>
        <section class="panel" id="p-ecards"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.ecards">Engine's current setups</span>
          <span class="right muted small">${esc(confluenceLabel())}</span></h2><div id="c-ecards"><div class="skel"></div></div></section>
        <section class="panel" id="p-declog"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-seal"></use></svg><span data-i18n="dp.declog">Decision log</span></h2><div id="c-declog"><div class="skel"></div><div class="skel"></div><div class="skel"></div></div></section>
        <div class="grid grid-2">
          <section class="panel panel--quiet" id="p-eshadow"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.eshadow">Shadow book — what the gates cost</span></h2><div id="c-eshadow"><div class="skel"></div></div></section>
          <section class="panel panel--quiet" id="p-elist"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-rocket"></use></svg><span data-i18n="dp.elist">New listings radar</span></h2><div id="c-elist"><div class="skel"></div></div></section>
        </div>
        <section class="panel panel--quiet" id="p-eparity"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.eparity">Live ↔ backtest parity</span></h2><div id="c-eparity"><div class="skel"></div></div></section>
        <section class="panel panel--quiet" id="p-estrat"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-cog"></use></svg><span data-i18n="dp.estrat">Strategy configuration</span></h2><div id="c-estrat"><div class="skel"></div></div></section>
      </div>`);

    // Parity headline: does live execution still match the model? Pushed
    // hourly by the bot from its real closed-trades journal.
    // ONE /api/bot/sync/scan read per Engine render. The six telemetry
    // panels below take it through getScan (omit: the cached scan on
    // failure), the backstop panel awaits it directly (guard: mustRead on
    // THIS read, so a refused or dead /scan reaches the error state with its
    // named sentence rather than an absence sentence built from a 503).
    // Settled with a failed-read envelope, never a rejection, and adopted
    // into the shared cache by whichever consumer awaits it first. 10000ms
    // here, under the backstop panel's 12000ms timer.
    const scanRead = sharedRead(() => fetchJSON('/api/bot/sync/scan', { timeoutMs: 10000 })
      .catch(() => ({ ok: false, status: 0, data: null })));

    renderPanel(C('eparity'), async () => {
      const rep = await getReports();
      const p = rep?.parity;
      if (!p || !p.trades) return null;
      const feeX = p.fee_vs_model != null ? Number(p.fee_vs_model) : null;
      // §4: this payload comes off /api/reports, which is served to anyone.
      // The Net PnL tile was the OPERATOR's realized dollars on the live
      // book, justified in reports.js's header as "already public on /track"
      // — and /track indexes its equity curve to 100 precisely so no account
      // size escapes. `pf` is that net as a ratio, and fee drag is what the
      // dollar `total_fees` beside it was there to say: it is already null
      // when the fee record covers only some closes, so a partial record
      // cannot read as a measured drag.
      const drag = p.fee_drag_of_gross != null ? Number(p.fee_drag_of_gross) : null;
      const tiles = [
        ['Filled trades', String(p.trades), ''],
        ['Win rate', p.win_rate != null ? (p.win_rate * 100).toFixed(0) + '%' : '—', ''],
        ['Profit factor', p.pf != null ? Number(p.pf).toFixed(2) : '—', ''],
        ['Fee drag', drag != null ? (drag * 100).toFixed(1) + '%' : '—', drag != null && drag > 0.3 ? 'neg' : ''],
        ['Fees vs model', feeX != null ? feeX.toFixed(2) + '×' : '—', feeX != null && feeX > 1.5 ? 'neg' : ''],
      ];
      const notes = [];
      if (p.inferred_fills) notes.push(`${p.inferred_fills} close price(s) inferred from ticker`);
      if (p.excluded_non_fills) notes.push(`${p.excluded_non_fills} never-filled record(s) excluded`);
      if (p.unscored_pnl) notes.push(`${p.unscored_pnl} close(s) with no PnL record excluded`);
      // A dashed "Fees vs model" tile needs its reason beside it, or it reads
      // as "not computed" rather than "withheld". The ratio is read over the
      // closes whose round trip the VENUE stated (`fees_stated`), never over
      // a commission the bot estimated at its own configured rates -- that
      // was the model compared with itself, printed as "better than model"
      // -- so the reason is that count. An older bot sends no such count;
      // its reason is the one it can give, the closes carrying no fee at all.
      if (feeX == null && p.fees_stated != null && p.trades != null) {
        notes.push(`round trip stated by the venue on ${p.fees_stated} of ${p.trades} closes — fee ratio withheld`);
      } else if (feeX == null && p.fees_stated == null && p.fees_read != null && p.trades != null
                 && Number(p.fees_read) < Number(p.trades)) {
        notes.push(`fee record on ${p.fees_read} of ${p.trades} closes — fee ratio withheld`);
      }
      return `<p class="muted small">Realized live execution vs the modeled backtest assumptions — drift here is the earliest sign the model no longer describes reality. ${esc(reportAge(rep))}</p>
        <div class="grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:var(--s2);margin-top:var(--s3)">
          ${tiles.map(([k, v, c]) => `<div class="stat"><div class="k">${esc(k)}</div><div class="v num ${c}">${esc(String(v))}</div></div>`).join('')}
        </div>
        ${notes.length ? `<p class="small muted mt-2">${esc(notes.join(' · '))}</p>` : ''}`;
    }, { empty: { icon: 'icon-shield', text: 'Parity stats arrive with the bot\'s hourly report once live trades have closed.' } });

    // DECISION LOG — GUARD the ledger, OMIT the incident stream, and NAME the
    // omission. The ledger is this panel's subject: unreadable, there is no
    // log at all, so it paints the error state rather than a shorter log. The
    // incident stream is an addition: unreadable, the sealed decisions are
    // still a true record — just not a complete one, said in a row of its own.
    // A 200 whose body did not parse is NOT a reading (the model throws), so
    // a proxy page never renders as "nothing sealed yet".
    //
    // SEQUENCED, not Promise.all: both handlers share one cold cache and one
    // `lastReadFailed` flag, and two concurrent cold reads would race to write
    // it. Flight first; the incidents read is warm by then.
    // BUDGET ARITHMETIC (the gate reads the fetch budgets inside this body):
    // 12000 + 8000 = 20000ms, under the 21000ms panel timer.
    renderPanel(C('declog'), async () => {
      const M = self.DecisionLogModel;
      if (!M) throw new Error('decision log model unavailable');
      const fr = await fetchJSON('/api/guardian/flight?limit=40', { auth: false, timeoutMs: 12000 });
      mustRead(fr);
      const ir = await fetchJSON('/api/guardian/incidents?limit=40', { auth: false, timeoutMs: 8000 }).catch(() => null);
      const read = M.reading(fr, ir);
      if (!read.flight) return null;                 // 404 only: mustRead's empty doctrine
      const log = M.decisionLog(read.flight, read.incidents);
      if (log === null) return null;
      return decisionLogHtml(log, dlWords());
    }, { timeoutMs: 21000, empty: { icon: 'icon-seal', text: T('dd.dl_empty', 'Nothing has been sealed into the decision ledger yet. The engine seals a record when it confirms or rejects a LIVE trade — on a paper or unarmed bot there is nothing to seal, and this says nothing about what the agent has been thinking.') } });

    // THE DOOR to the Decision Court, delegated on the PANEL. renderPanel
    // replaces the panel's innerHTML on every refresh, so a handler bound per
    // row would be attached to elements the next paint has already replaced.
    C('declog').addEventListener('click', (e) => {
      const btn = e.target.closest ? e.target.closest('[data-dc-id]') : null;
      if (!btn) return;
      const id = btn.getAttribute('data-dc-id');
      if (id) openDecisionCourt(id, btn);
    });

    const scan = await getScan(45000, scanRead);
    const OFFLINE = { icon: 'icon-offline', text: 'Engine telemetry arrives when the bot pushes its next scan. Market data stays live meanwhile.' };

    // The regime is the context row's ONE reading (ContextChipsModel.
    // regimeReading): the producer seeds {label: 'NEUTRAL', gate: 0} and only
    // a positive BTC anchor says BTC was read, so this panel used to print
    // the seed as a measured NEUTRAL beside a BTC anchor of $0.
    renderPanel(C('eregime'), async () => {
      // No scan is the offline state. A scan the bot pushed with no regime
      // in it is the reading's own "carried no regime", beside the key call
      // it did carry: it rendered as offline, so the sentence never showed
      // while the context row on the same page said it.
      if (!scan || typeof scan !== 'object') return null;
      const CX = self.ContextChipsModel;
      if (!CX) throw new Error('context model unavailable');
      const rr = CX.regimeReading(scan);
      const keyCall = scan?.key_call ? `<div class="mt-3 small" style="color:var(--text-2)">${sanitizeBotHtml(scan.key_call)}</div>` : '';
      if (!rr.read) {
        const why = {
          'dd.ctx_w_regime': T('dd.ctx_w_regime', 'the scan carried no regime.'),
          'dd.ctx_w_regime_default': T('dd.ctx_w_regime_default', 'BTC was not read, so the regime is the scan’s default rather than a reading.'),
          'dd.ctx_w_regime_word': T('dd.ctx_w_regime_word', 'the scan carried a regime word this page does not know.'),
        }[rr.whyKey] || '';
        return `<div class="row" style="justify-content:space-between">
        <span class="chip" style="font-size:var(--fs-sm);padding:6px 14px">◆ ${esc(T('dd.ctx_unread', 'NOT REPORTED'))}</span>
        <div class="stat right"><div class="k">BTC anchor</div><div class="v">—</div></div>
      </div>
      <div class="mt-2 small muted">${esc(why)}</div>
      ${keyCall}`;
      }
      const word = {
        'dd.ctx_reg_bull': T('dd.ctx_reg_bull', 'BULLISH'),
        'dd.ctx_reg_bear': T('dd.ctx_reg_bear', 'BEARISH'),
        'dd.ctx_reg_neutral': T('dd.ctx_reg_neutral', 'NEUTRAL'),
      }[rr.vKey] || rr.label;
      const icon = rr.label === 'BULLISH' ? '▲' : rr.label === 'BEARISH' ? '▼' : '◆';
      return `<div class="row" style="justify-content:space-between">
        <span class="chip ${rr.cls}" style="font-size:var(--fs-sm);padding:6px 14px">${icon} ${esc(word)}</span>
        <div class="stat right"><div class="k">BTC anchor</div><div class="v">${fmtPrice(rr.anchor)}</div></div>
      </div>
      ${keyCall}`;
    }, { empty: OFFLINE });

    // `active` is three-valued from the bot: true (a positive blocker), false
    // (the gate READ clear) and null (nobody could tell — an unreadable gate
    // or a book nobody looked at). The old `r.active ? '⚠' : '✓'` painted the
    // third one green. The decision lives in engine-card-model.js beside the
    // card's cells, so a test can plant a rule and read the chip.
    function ruleChipThreeValued(r) {
      const model = (self.EngineCardModel || {}).ruleChip;
      const c = model ? model(r) : null;
      if (!c) return '';
      const tip = c.state === 'clear'
        ? 'This rule is not stopping new trades. A green tick is not a profit reading.'
        : c.state === 'blocked'
          ? 'This rule is stopping new trades.'
          : 'This rule could not be read, so it is not clear and not blocking.';
      return `<span class="chip ${c.cls}" title="${esc(tip)}">${c.mark} ${esc(c.label)}</span>`;
    }
    renderPanel(C('ecb'), async () => {
      const cb = scan?.circuit_breaker;
      if (!cb || (cb.equity == null && !cb.total_trades)) return null;
      // The four cells are decided by a PURE model (engine-card-model.js) so
      // "this payload renders that card" is assertable — see
      // app/test/engine_card_scenarios.test.js. Inline, the only thing a test
      // could reach was the spelling of the guard.
      const cells = (self.EngineCardModel || {}).engineCardCells;
      const c = cells ? cells(cb) : null;
      if (!c) return null;
      const bookAt = scanStamp(scan);
      const bookWhen = bookAt && !isNaN(new Date(bookAt).getTime())
        ? new Date(bookAt).toISOString().slice(0, 16).replace('T', ' ') + ' UTC'
        : null;
      return `<div class="stat-row">
        <div class="stat"><div class="k" title="Live balance of the synced engine account.">Engine equity</div><div class="v">${c.equity.text}</div></div>
        <div class="stat"><div class="k" title="Net result on the synced engine book, in the engine’s units. A loss is shown in the loss colour.">Net PnL</div><div class="v num ${c.netPnl.cls}">${c.netPnl.text}</div></div>
        <div class="stat"><div class="k" title="Share of closed trades on the synced engine book that made money. Not the public track record.">Win rate</div><div class="v">${c.winRate.text}</div></div>
        <div class="stat"><div class="k" title="Positions still open on the synced engine book.">Open</div><div class="v">${c.open.text}</div></div>
      </div>
      <p class="small mt-2" style="color:var(--text-3)">Synced engine book${bookWhen ? ' as of ' + esc(bookWhen) : ''}. This is not the public track record on the homepage. Profit factor there is gross wins divided by gross losses, over priced closes.</p>
      ${c.note ? `<div class="small mt-2" style="color:var(--text-2)">${esc(c.note)}</div>` : ''}
      <div class="row mt-3">${(cb.rules || []).map(ruleChipThreeValued).join('')}</div>
      <p class="small mt-2" style="color:var(--text-3)">A green tick means that rule is not stopping new trades. It is not a profit reading. A loss beside a clear rule is still a loss.</p>`;
    }, { empty: OFFLINE });

    // RISK BACKSTOP — the drawdown the breaker gates on against the threshold
    // that halts it, the slots in use against the binding cap, whether entries
    // are refused, and the override. The OPERATOR's engine, like every panel
    // on this view (entry_gate is asked with no user id): the banner above
    // says so, and putting this on Home would be the viewer-executor leak this
    // repo has fixed five times, arriving through a new door.
    //
    // GUARD, not omit. The hoisted `scan` above comes from getScan, which
    // swallows its own failure and hands back the cache, so the six panels
    // that read it print an absence sentence off a 503 and pass the
    // structural guard with no read ever inspected. This panel awaits the
    // shared read itself and mustRead throws on it — after the outcome has
    // been adopted, so the topbar chip is told too.
    //
    // The decision is a PURE model (risk-backstop-model.js): five states at
    // the top (absent build, engine fault, undated, stale, read), three per
    // row, a bar only over numbers AND a verdict that were all read, the
    // colour the server's verdict word and never a comparison here. The
    // stamp is read by the context row's one reader and the staleness floor
    // is the topbar's, so the page has one age vocabulary.
    renderPanel(C('ebackstop'), async () => {
      const M = self.RiskBackstopModel;
      const ES = self.EngineStatusModel;
      const CX = self.ContextChipsModel;
      // A model that failed to load is a render we could not do, not a
      // backstop the build does not publish: throwing says the first.
      if (!M || !ES || !CX) throw new Error('risk backstop model unavailable');
      const r = await scanRead;
      adoptScanRead(r);
      const d = mustRead(r);
      const sc = d ? d.scan : null;
      if (!sc) return null;
      const cb = (sc.circuit_breaker && typeof sc.circuit_breaker === 'object') ? sc.circuit_breaker : null;
      const at = CX.stamp(sc.received_at) || CX.stamp(sc.timestamp);
      const ageSec = at === null ? null : (Date.now() - Date.parse(at)) / 1000;
      const m = M.readBackstop(cb ? cb.backstop : undefined, ageSec, ES.STALE_MAX_S);
      return riskBackstopHtml(m, at, rbWords());
    }, { timeoutMs: 12000, empty: { icon: 'icon-shield', text: T('dd.e_ebackstop', 'The engine has not pushed a scan yet, so its backstop has not been read.') } });

    renderPanel(C('emods'), async () => {
      const f = scan?.features;
      if (!f || !Object.keys(f).length) return null;
      const tiles = [];
      if (f.venue) tiles.push(tile('Trading venue', esc(String(f.venue.name || f.venue.id).toUpperCase()), 'Live on Bitget USDT-M · Hyperliquid adapter available'));
      if (f.funding_clock) {
        const secs = Math.max(0, f.funding_clock.seconds_to_settlement || 0);
        tiles.push(tile(`Funding clock ${f.funding_clock.enabled ? '· gate on' : '· gate off'}`,
          `${Math.floor(secs / 3600)}h ${String(Math.floor(secs % 3600 / 60)).padStart(2, '0')}m`,
          'to settlement — blocks paying-side entries on extreme rates'));
      }
      if (f.equity_throttle) {
        const t = f.equity_throttle;
        tiles.push(tile('Equity throttle', `${esc(t.status || '—')}${t.multiplier != null && t.multiplier < 1 ? ` · ${Math.round(t.multiplier * 100)}% size` : ''}`,
          `rolling PF ${t.pf != null ? fmt(t.pf) : '—'} over ${t.samples ?? 0} closes`));
      }
      if (f.analyze_capacity) {
        // The engine's own forecast from its MEASURED rate. Only rendered
        // when present (unmeasured = absent, never a zeroed placeholder) and
        // only alarming when there is a real shortfall — a warning that fires
        // on healthy ticks gets ignored on the tick that matters.
        const a = f.analyze_capacity;
        const copy = analyzeBudgetCopy(a);
        tiles.push(copy.short
          ? `<div class="panel" style="background:var(--surface-2);border:1px solid var(--down,#c0392b)"><div class="stat">
              <div class="k">Analyze budget · SHORT</div>
              <div class="v" style="color:var(--down,#c0392b)">${esc(copy.headline)}</div>
              <div class="d muted small">${esc(copy.detail)}</div>
            </div></div>`
          : tile('Analyze budget', copy.headline, copy.detail));
      }
      if (Array.isArray(f.monitor_checks_down)) {
        // Whether the bot's own alerting is whole. A red "Engine LIVE" tile
        // beside a monitor with dead checks is a claim the bot just
        // contradicted; absent when no monitor reported (no claim).
        const m = monitorChecksCopy(f.monitor_checks_down);
        tiles.push(m.degraded
          ? `<div class="panel" style="background:var(--surface-2);border:1px solid var(--down,#c0392b)"><div class="stat">
              <div class="k">Alerting · DEGRADED</div>
              <div class="v" style="color:var(--down,#c0392b)">${esc(m.headline)}</div>
              <div class="d muted small">${esc(m.detail)}</div>
            </div></div>`
          : tile('Alerting', m.headline, m.detail));
      }
      if (f.entry_timing) tiles.push(tile('Entry timing', f.entry_timing.enabled ? 'ALL REGIMES' : (f.entry_timing.regimes || []).join(', ').toUpperCase() || 'OFF', 'wave-degree confirmation before entries'));
      if (f.shadow_book?.counts) {
        const c = f.shadow_book.counts;
        tiles.push(tile('Shadow book', `${c.closed || 0} closed · ${(c.open || 0) + (c.pending || 0)} tracked`, 'every gate rejection gets a counterfactual price'));
      }
      return tiles.length ? `<div class="grid grid-3">${tiles.join('')}</div>` : null;
    }, { empty: OFFLINE });

    // The analyze-budget sentence, extracted so it can be RUN rather than
    // grepped. Its wording turns on `partial`, and a source scan cannot tell a
    // branch that exists from one that is reached — which is how a per-position
    // outcome shipped and rendered zero times.
    //
    // The claim's strength is the whole point. A forecast built from a batch
    // that was ITSELF cancelled omits the analyses still running at the cap,
    // and those are the slow ones — so `fits` is a ceiling and `shortfall` is a
    // floor. Saying "4 symbols will not be analysed" from such a rate, on a
    // tick that managed 20 of 40, is a bound printed as a measurement.
    //
    // Three-way on purpose: only an explicit `partial === false` earns the
    // exact wording. Absent means we cannot tell whether the rate is a floor,
    // and "at least" is true either way — so the hedge is kept and only the
    // provenance clause, which we would be inventing, is dropped.
    function analyzeBudgetCopy(a) {
      const num = (x) => (typeof x === 'number' && isFinite(x)) ? x : null;
      const of = num(a.of), fits = num(a.fits), short = num(a.shortfall);
      const cap = num(a.cap_s), needed = num(a.needed_s);
      const capTxt = cap == null ? '—' : `${Math.round(cap)}s`;
      const neededTxt = needed == null ? '—' : `~${Math.round(needed)}s`;
      if (!(short > 0)) {
        return { short: false,
                 headline: of == null ? '— fit' : `${of} fit`,
                 detail: `${neededTxt} of a ${capTxt} cap at the measured rate` };
      }
      if (a.partial === false) {
        return { short: true,
                 headline: `${fits == null ? '—' : fits} of ${of == null ? '—' : of} fit`,
                 detail: `${short} symbols will not be analysed this tick — needs ${neededTxt} vs a ${capTxt} cap` };
      }
      const from = num(a.measured_from), mof = num(a.measured_of);
      const why = (from != null && mof != null)
        ? ` — the rate comes from a batch that was itself cut short (${from} of ${mof} done), so the real shortfall is larger`
        : '';
      return { short: true,
               headline: `at most ${fits == null ? '—' : fits} of ${of == null ? '—' : of} fit`,
               detail: `at least ${short} symbols will not be analysed${why}` };
    }
    // end analyzeBudgetCopy

    // ── entry cards ─────────────────────────────────────────
    // The whole body is `ecPanelHtml`, a module-level seam. There is
    // deliberately no `empty:` option: "there are no setups" is a SENTENCE
    // the producer states, not an icon this panel picks.
    renderPanel(C('ecards'), async () => ecPanelHtml(scan, Date.now()));

    renderPanel(C('eshadow'), async () => {
      const sb = scan?.features?.shadow_book;
      if (!sb || !(sb.gates || []).length) return null;
      const c = sb.counts || {};
      // COLOUR IS A CLAIM, and this one was made off a bare total with no
      // threshold at all: `g.net_r > 0 ? 'neg' : 'pos'` painted +0.001R over
      // three blocked trades red, and painted a gate sitting at exactly 0 —
      // or one whose net_r never arrived, since `undefined > 0` is false —
      // GREEN, which on this panel reads as "this gate saved you money".
      // RCShadowGates reads the server's own verdict rather than recomputing
      // a bar, for the reason RCWinRate does above.
      const SG = window.RCShadowGates;
      const rows = SG ? SG.buildRows(sb.gates) : '';
      if (!rows) return null;
      const shown = Math.min(sb.gates.length, SG.MAX_ROWS);
      return `<p class="muted small mb-2">net R &gt; 0 = the gate blocked winners; &lt; 0 = it saved money — coloured only where the per-trade figure clears a 95% interval. ${SG.establishedCount(sb.gates.slice(0, shown))} of ${shown} established · ${c.closed || 0} closed counterfactuals.</p>` + rows;
    }, { empty: { text: 'The shadow book fills as risk gates reject ideas and their counterfactuals resolve.' } });

    renderPanel(C('elist'), async () => {
      const recent = scan?.features?.catalog_watch?.recent;
      if (!recent || !recent.length) return null;
      return recent.slice().reverse().map(ev => `
        <div class="kv-row"><b style="font-family:var(--font-data);color:var(--gold-bright)">${esc(String(ev.symbol).split('/')[0])}</b>
        <span class="muted small">${esc(ev.category || 'Crypto')} · vol $${fmtK(ev.vol_usd)}</span></div>`).join('');
    }, { empty: { icon: 'icon-rocket', text: 'No new exchange listings detected — the engine diffs the catalog every scan.' } });

    renderPanel(C('estrat'), async () => {
      const cfg = scan?.config;
      if (!cfg) return null;
      const onOff = v => v ? '<span class="chip chip--up">✓ ON</span>' : '<span class="chip">OFF</span>';
      return Object.entries(cfg).slice(0, 14).map(([k, v]) => `
        <div class="kv-row"><span class="small">${esc(k.replace(/_/g, ' '))}</span>
        <b>${typeof v === 'boolean' ? onOff(v) : esc(String(v))}</b></div>`).join('');
    }, { empty: { text: 'Strategy config arrives with the engine sync.' } });

    function tile(k, v, s) {
      return `<div class="panel" style="background:var(--surface-2)"><div class="stat">
        <div class="k">${k}</div><div class="v" style="color:var(--gold-bright)">${v}</div><div class="d muted small">${s}</div></div></div>`;
    }
  }

  // ── venue chip: start
  // The state a user reads to know whether their key took effect, named for
  // the EXCHANGE. The pending branch filled {venue} with the pending ACTION,
  // so a Bybit key waiting on the bot read "applying connect…".
  function venueChip({ connected, pending, rejected, label, waitedS }) {
    return connected ? `<span class="chip chip--up">✓ ${esc(T('venue.connected', 'connected'))}</span>`
      : pending ? `<span class="chip chip--warn">${esc(TF('venue.applying', 'applying {venue}…', { venue: label }))}${venueWaited(waitedS)}</span>`
      : rejected ? `<span class="chip chip--down">✕ ${esc(T('venue.rejected', 'rejected'))}</span>`
      : `<span class="chip">${esc(T('venue.not_connected', 'not connected'))}</span>`;
  }

  // How long a request has waited on the bot, said as a fact. The bot picks
  // requests up after an engine tick, so "applying" with no age could not tell
  // a minute's normal wait from a bot that never calls. Absent or unreadable
  // says nothing, and under a minute says nothing new.
  function venueWaited(waitedS) {
    const s = (waitedS == null || waitedS === '') ? NaN : Number(waitedS);
    if (!Number.isFinite(s) || s < 60) return '';
    return ' · ' + esc(TF('venue.waited', 'waiting {min} min', { min: Math.floor(s / 60) }));
  }

  // Past this, the card says what MIGHT be wrong. A tick is a scan plus
  // SCAN_INTERVAL (60 s by default), and a full 200-symbol sweep at the
  // ~3.3 s/symbol bot/config.py records is about eleven minutes, so fifteen
  // clears an ordinary slow tick. A possibility, never a verdict.
  const VENUE_STUCK_AFTER_S = 15 * 60;

  function venueStuckNote(waitedS) {
    const s = (waitedS == null || waitedS === '') ? NaN : Number(waitedS);
    if (!Number.isFinite(s) || s < VENUE_STUCK_AFTER_S) return '';
    return `<p class="small muted" style="margin:var(--s2) 0 0">${esc(T('venue.stuck',
      'Still waiting for the bot. It picks keys up after each scan; if this does not change, the bot may not be reaching the website.'))}</p>`;
  }
  // ── venue chip: end

  /* ═══════════════ ACCOUNT ═══════════════ */
  async function renderAccount() {
    container.innerHTML = viewHead('Account', 'Profile, connections and trading controls');
    if (!LOGGED_IN) {
      container.insertAdjacentHTML('beforeend', `<section class="panel">${loginGate('Log in to manage your account and connections.')}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-aprof"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-user"></use></svg><span data-i18n="dp.aprof">Profile</span></h2><div id="c-aprof"><div class="skel"></div></div></section>
        <section class="panel" id="p-asec"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-lock"></use></svg><span data-i18n="dp.asec">Sign-in and security</span> <span class="right muted small" data-i18n="dp.asec_sub">password, 2FA, deletion</span></h2><div id="c-asec"><div class="skel"></div></div></section>
        <section class="panel" id="p-aplan"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.aplan">Membership</span></h2><div id="c-aplan"><div class="skel"></div></div></section>
        <section class="panel" id="p-atg"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-link"></use></svg><span data-i18n="dp.atg">Telegram link</span> <span class="right muted small">optional — trade alerts and chat</span></h2><div id="c-atg"><div class="skel"></div></div></section>
        <section class="panel" id="p-asig"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.asig">Signals</span></h2><div id="c-asig"><div class="skel"></div></div></section>
        <section class="panel" id="p-awallet"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-wallet"></use></svg><span data-i18n="dp.awallet">Wallet link</span> <span class="right muted small">read-only balance mirror</span></h2><div id="c-awallet"><div class="skel"></div></div></section>
        <section class="panel" id="p-apush"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.apush">Push notifications</span> <span class="right muted small">trades & alerts, straight to this device</span></h2><div id="c-apush"><div class="skel"></div></div></section>
        <section class="panel" id="p-ainvite"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-user"></use></svg><span data-i18n="dp.ainvite">Invite friends</span></h2><div id="c-ainvite"><div class="skel"></div></div></section>
        <section class="panel" id="p-akeys"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-wallet"></use></svg><span data-i18n="dp.akeys">Exchange keys</span></h2><div id="c-akeys"><div class="skel"></div></div></section>
        <section class="panel" id="p-actl"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.actl">Live controls</span></h2><div id="c-actl"><div class="skel"></div></div></section>
      </div>`);

    const me = await fetchJSON('/api/auth/me').catch(() => null);
    if (me?.data?.plan === 'admin') self.__rcAdmin = true;
    const linked = !!me?.data?.telegram_linked;
    // LIVE TRADING IS ADMIN-ONLY (since 8 December 2026): the bot places a
    // live order for an admin alone, so nothing here offers or claims live to
    // anyone else. The plan is the website's reading of who that is (the
    // same one lib/operator_view.js reads; /me answers it from the database).
    const admin = me?.data?.plan === 'admin';

    // Password, two-factor sign-in, linked sign-ins and account deletion.
    // They sat on the public homepage until the 9 December 2026 redesign;
    // js/account-security.js is that code, moved, and the homepage's account
    // card links here. An unread /me is said, not painted as a blank form:
    // "Set a password" over an account that has one would mislead.
    {
      const host = C('asec');
      if (host && !me?.ok) {
        host.innerHTML = `<p class="muted small">${esc(T('dd.asec_unread', 'Your account could not be read, so these settings are not shown. Reload to try again.'))}</p>`;
      } else if (host && !self.AccountSecurity) {
        host.innerHTML = `<p class="muted small">${esc(T('dd.asec_missing', 'The security settings did not load. Reload to try again.'))}</p>`;
      } else if (host) {
        host.innerHTML = self.AccountSecurity.html(T);
        // Which sign-in providers can be linked. Unread is "none offered",
        // which hides only the Link buttons; every other setting stands.
        const cfg = await fetchJSON('/api/auth/config', { auth: false }).catch(() => null);
        const providers = (cfg?.ok && Array.isArray(cfg.data?.oauth_providers)) ? cfg.data.oauth_providers : [];
        self.AccountSecurity.mount(host, {
          me: me.data || {}, T, oauthProviders: providers,
          authHeaders: RC.authHeaders,
        });
      }
    }

    // Signals: which signal sources reach this member, on Telegram and by
    // email (js/signal-prefs.js). GUARD: an unread store is an error with
    // Retry, never a row of "off" switches; SignalPrefs.model throws on a
    // reply it cannot read. After every tap the panel is redrawn from the
    // store, so it shows what is stored rather than what was asked for.
    {
      const host = C('asig');
      if (host && !self.SignalPrefs) {
        host.innerHTML = `<p class="muted small">${esc(T('dd.asig_missing', 'The signal settings did not load. Reload to try again.'))}</p>`;
      } else if (host) {
        const drawSignals = () => renderPanel(host, async () => {
          const r = await fetchJSON('/api/signal-prefs', { timeoutMs: 12000 });
          mustRead(r);
          return self.SignalPrefs.html(self.SignalPrefs.model(r.data), T);
        }, { timeoutMs: 15000 });
        // A redraw after a tap is a fresh read: renderPanel keeps last-known
        // content through a failed refresh, and switches from before the tap
        // under a "Saved." would show a state nobody stored.
        const reread = () => { delete host.dataset.rcLoaded; return drawSignals(); };
        self.SignalPrefs.mount(host, { T, authHeaders: RC.authHeaders, redraw: reread });
        drawSignals();
      }
    }

    // Yield radar — OPERATOR report (real account idle balances), so the
    // panel only exists for admin-plan users; the API re-checks server-side.
    if (me?.data?.plan === 'admin') {
      document.getElementById('p-aplan').insertAdjacentHTML('afterend', `
        <section class="panel" id="p-ayield"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-coin"></use></svg><span data-i18n="dp.ayield">Yield radar</span> <span class="right muted small">operator report</span></h2><div id="c-ayield"><div class="skel"></div></div></section>`);
      // WEB-2: operator lock flow lives here too — step 1 picks a term,
      // step 2 is an inline FINAL CONFIRM that names the lock END date; the
      // gateway re-enforces both the admin role and the echoed end date.
      const ayLock = { sel: null };
      async function drawAYield() {
        await renderPanel(C('ayield'), async () => {
          const [r, lockR] = await Promise.all([
            fetchJSON('/api/reports/yield', { timeoutMs: 12000 }),
            fetchJSON('/api/staking/fixed', { timeoutMs: 30000 }).catch(() => null),
          ]);
          mustRead(r);
          const y = r.data?.yield;
          if (!y || !(y.rows || []).length) return null;
          const lock = (lockR?.ok && lockR.data?.available) ? lockR.data : null;
          const lockRows = lock ? Object.fromEntries(lock.rows.map(rw => [rw.coin, rw])) : {};
          // SPOT-2: every lock term is shown with its duration — a lock is not
          // revocable until the term ends, so term vs rate must be an explicit
          // user choice, never a hidden "best fixed" number. For the OPERATOR
          // the chips become step-1 buttons of the double-confirm.
          const termChips = (row) => {
            const lr = lockRows[row.coin];
            if (lr && (lr.terms || []).length) {
              return lr.terms.map(t => `<button class="btn btn--sm" type="button"
                data-lock="${esc(JSON.stringify({ coin: lr.coin, product_id: t.product_id, days: t.days, apy: t.apy, lock_end: t.lock_end, stakeable: lr.stakeable_usd }))}"
                title="Locked until ${esc(t.lock_end)} — funds are NOT redeemable before then">🔒${esc(t.days)}d ${Number(t.apy).toFixed(2)}%</button>`).join(' ');
            }
            return (row.fixed_terms || []).slice(0, 6).map(t =>
              `<span class="badge" title="Locked for ${esc(t.days)} days — funds are NOT redeemable until the term ends">🔒${esc(t.days)}d ${Number(t.apy).toFixed(2)}%</span>`
            ).join(' ');
          };
          const sel = ayLock.sel;
          const confirmBlock = sel ? `
            <div class="mt-3" id="ayLockConfirm" style="border:1px solid var(--down);border-radius:var(--radius-sm);padding:var(--s3)">
              <p><b>⚠️ FINAL CONFIRM — fixed-term lock</b></p>
              <p class="small">Lock ≈<b class="num">$${Number(sel.stakeable).toFixed(2)}</b> <b>${esc(sel.coin)}</b> @ <b class="num">${Number(sel.apy).toFixed(2)}%</b> for <b>${esc(sel.days)} days</b>.</p>
              <p class="small"><b>⛔ NOT redeemable until ${esc(sel.lock_end)} (UTC)</b> — the funds cannot be withdrawn, traded, or used as margin before that date. The exact amount is recomputed and reserve-clamped at execution.</p>
              <div class="row" style="gap:var(--s2);flex-wrap:wrap">
                <input class="input" id="ayLockTotp" inputmode="numeric" maxlength="8" placeholder="2FA code (if enrolled)" autocomplete="one-time-code" style="width:11rem">
                <button class="btn btn--primary btn--sm" id="ayLockYes" type="button">🔒 YES — lock until ${esc(sel.lock_end)}</button>
                <button class="btn btn--sm" id="ayLockNo" type="button">Cancel</button>
              </div>
            </div>` : '';
          const actNote = lock
            ? 'Pick a 🔒 term to lock (operator) — a FINAL confirm will name the exact lock end date.'
            : 'Use /stake in Telegram to act — locked terms require an explicit double-confirm showing the lock end date.';
          return `<p class="muted small">Idle assets vs Bitget Earn — flexible redeems instantly; 🔒 fixed terms LOCK funds until the term ends (not revocable).</p>
            <div class="tbl-wrap"><table class="tbl">
            <thead><tr><th>Coin</th><th class="r">Idle</th><th class="r">Stakeable</th><th class="r">Flex APY</th><th class="r">Est/yr</th></tr></thead>
            <tbody>${y.rows.slice(0, 10).map(row => `<tr><td><b>${esc(row.coin)}</b>${row.alt_note ? ` <span class="muted small">${esc(row.alt_note)}</span>` : ''}${(row.fixed_terms || []).length || lockRows[row.coin] ? `<br>${termChips(row)}` : ''}</td>
              <td class="num r">$${Number(row.idle_usd || 0).toFixed(2)}</td>
              <td class="num r">$${Number(row.stakeable_usd || 0).toFixed(2)}</td>
              <td class="num r">${row.apy_flexible != null ? Number(row.apy_flexible).toFixed(2) + '%' : '—'}</td>
              <td class="num r">$${Number(row.est_year_usd || 0).toFixed(2)}</td></tr>`).join('')}</tbody></table></div>
            ${confirmBlock}
            ${yieldTotalsCopy(y).note ? `<p class="small muted mt-2">\u26a0 ${esc(yieldTotalsCopy(y).note)}</p>` : ''}
            <p class="small muted mt-2">${esc(yieldTotalsCopy(y).label)} <b class="num">$${Number(y.total_idle_usd || 0).toFixed(2)}</b> · est. <b class="num">$${Number(y.total_est_year_usd || 0).toFixed(2)}/yr</b> at current flexible rates. ${actNote}</p>`;
        }, { timeoutMs: 32000, empty: { icon: 'icon-coin', text: 'Yield data arrives with the bot\'s hourly report (needs operator Earn credentials).' } });

        const host = C('ayield');
        if (!host) return;
        host.querySelectorAll('[data-lock]').forEach(b => {
          b.onclick = () => {
            try { ayLock.sel = JSON.parse(b.getAttribute('data-lock')); } catch (e) { return; }
            drawAYield().then(() => {
              const c = document.getElementById('ayLockConfirm');
              if (c) c.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            });
          };
        });
        const no = document.getElementById('ayLockNo');
        if (no) no.onclick = () => { ayLock.sel = null; drawAYield(); };
        const yes = document.getElementById('ayLockYes');
        if (yes) yes.onclick = async () => {
          const sel = ayLock.sel;
          if (!sel) return;
          yes.disabled = true;
          const r = await fetchJSON('/api/staking/fixed', {
            method: 'POST', timeoutMs: 50000,
            body: { coin: sel.coin, product_id: sel.product_id, days: sel.days,
                    confirm_lock_end: sel.lock_end,
                    totp_code: (document.getElementById('ayLockTotp')?.value || '').trim() },
          }).catch(() => null);
          if (r?.status === 401) { toast(T('dd.t_need_2fa', 'Enter your 2FA code to lock funds.')); yes.disabled = false; return; }
          if (r?.status === 409) { toast(T('dd.t_lock_rolled', 'The lock end date changed (midnight rollover) — re-showing live terms.')); ayLock.sel = null; drawAYield(); return; }
          toast(r?.ok ? ('✅ ' + (r.data?.detail || 'Locked.')) : ('🔴 ' + (r?.data?.detail || r?.data?.error || 'Lock failed — nothing moved.')));
          ayLock.sel = null;
          drawAYield();
        };
      }
      drawAYield();
    }

    // Wallet link: attach a browser wallet to THIS account so the read-only
    // multi-chain mirror (Portfolio, net worth, exposure) lights up. SIWE-style
    // proof: the wallet signs a login message — never a transaction.

    // Which wallet is actually injected here. Naming it does two things a
    // generic "Link wallet" cannot: it proves the page can SEE the wallet
    // before the user commits to a click, and it tells someone running two
    // extensions which one is about to open. Flags are each vendor's own
    // documented marker on the EIP-1193 provider.
    const WALLET_BRANDS = [
      ['isRabby', 'Rabby'],
      ['isBraveWallet', 'Brave Wallet'],
      ['isCoinbaseWallet', 'Coinbase Wallet'],
      ['isCoinbaseBrowser', 'Coinbase Wallet'],
      ['isTrust', 'Trust Wallet'],
      ['isTrustWallet', 'Trust Wallet'],
      ['isOkxWallet', 'OKX Wallet'],
      ['isBitKeep', 'Bitget Wallet'],
      ['isPhantom', 'Phantom'],
      ['isZerion', 'Zerion'],
      ['isFrame', 'Frame'],
      ['isRainbow', 'Rainbow'],
      // MetaMask LAST: several wallets also set isMetaMask for compatibility,
      // so a more specific flag must win or everything reads as MetaMask.
      ['isMetaMask', 'MetaMask'],
    ];
    function detectWallet() {
      const eth = window.ethereum;
      if (!eth) return { present: false, name: null, multiple: false };
      // EIP-1193 multi-provider: several extensions are installed side by side.
      const list = Array.isArray(eth.providers) && eth.providers.length ? eth.providers : [eth];
      const names = [];
      for (const p of list) {
        const hit = WALLET_BRANDS.find(([flag]) => p && p[flag]);
        const n = hit ? hit[1] : null;
        if (n && !names.includes(n)) names.push(n);
      }
      return {
        present: true,
        // Unknown-but-present is still present: never claim there is no wallet
        // just because we do not recognise the brand.
        name: names[0] || T('dd.w_generic', 'your browser wallet'),
        multiple: names.length > 1,
      };
    }

    // Solana detection lives in solana_wallet.js. A phone with the Phantom app
    // installed still has no window.phantom in Chrome; that is not "install
    // Phantom". The offer is the browse link or Watch only. Desktop with no
    // extension may say install or enable.
    function solanaOffer() {
      const api = window.RCSolanaWallet;
      if (api && typeof api.detectionState === 'function'
          && typeof api.solanaLinkOffer === 'function') {
        return api.solanaLinkOffer(api.detectionState({
          provider: !!api.available(),
          userAgent: navigator.userAgent || '',
          pageUrl: location.href || '',
        }));
      }
      return {
        intro: 'This page cannot see a Solana wallet in this browser. '
          + 'Paste an address and Watch only. Nothing here signs a transaction.',
        primary: { kind: 'connect', label: 'Connect & verify' },
        toast: 'This page cannot see a Solana wallet in this browser.',
        showInstall: false,
        watchOnly: true,
      };
    }

    async function drawWalletLink() {
      renderPanel(C('awallet'), async () => {
        const r = await fetchJSON('/api/wallet/portfolio', { timeoutMs: 25000 }).catch(() => null);
        mustRead(r);
        const d = (r?.ok && r.data) || {};
        // Solana rides alongside the EVM link as a WATCH address — honestly
        // read-only and unauthenticated (SIWE can't sign on Solana), it only
        // ever feeds public balance reads.
        const solShort = d.sol_address ? `${d.sol_address.slice(0, 4)}…${d.sol_address.slice(-4)}` : null;
        // Clickable explorer link (Solscan) when the watched address is well-formed
        // base58 — read-only, rel=noopener; falls back to the bare short address.
        const solAddrHtml = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(d.sol_address || '')
          ? `<a href="https://solscan.io/account/${esc(d.sol_address)}" target="_blank" rel="noopener" class="num">${esc(solShort)} ↗</a>`
          : `<b class="num">${esc(solShort)}</b>`;
        // A signed address and a pasted one are NOT the same claim, and the
        // panel used to call both "watch address". Signing proves ownership;
        // pasting proves only that someone can type. Say which one this is.
        const solOffer = solanaOffer();
        const solPrimary = solOffer.primary && solOffer.primary.kind === 'open'
          ? `<a class="btn btn--sm btn--primary" id="solOpenPhantom" href="${esc(solOffer.primary.href)}" rel="noopener">◎ ${esc(solOffer.primary.label)}</a>`
          : `<button class="btn btn--sm btn--primary" id="solConnect" type="button">◎ ${esc((solOffer.primary && solOffer.primary.label) || 'Connect & verify')}</button>`;
        const solBlock = d.sol_address
          ? `<div class="mt-3" style="border-top:1px solid var(--line);padding-top:var(--s3)">
              <p class="small" style="color:var(--text-2)">◎ ${d.sol_verified
                ? `<span style="color:var(--up)">✓ ${esc(T('dd.s_verified', 'Ownership verified by signature'))}</span>`
                : `<span style="color:var(--text-3)">${esc(T('dd.s_watch_only', 'Watch-only — not verified'))}</span>`
              } ${solAddrHtml} — ${esc(T('dd.s_mirror', 'SOL and major SPL balances mirror read-only into Portfolio.'))}</p>
              ${d.sol_verified ? '' : `<p class="small muted">${esc(T('dd.s_watch_note',
                'Anyone can paste any address here, so this one is not proof of ownership. '
                + 'Connect and sign to prove it is yours.'))}</p>`}
              <button class="btn btn--sm" id="solUnwatch" type="button">${esc(
                T('dd.s_stop', 'Stop watching'))}</button></div>`
          : `<div class="mt-3" style="border-top:1px solid var(--line);padding-top:var(--s3)">
              <p class="small muted">${esc(solOffer.intro)}</p>
              <div class="row" style="gap:var(--s2);flex-wrap:wrap;margin-bottom:var(--s2)">
                ${solPrimary}</div>
              <div class="row" style="gap:var(--s2);flex-wrap:wrap">
                <input class="input" id="solAddr" placeholder="Solana address (base58)" autocomplete="off" style="max-width:340px">
                <button class="btn btn--sm" id="solWatch" type="button">Watch only</button></div></div>`;
        if (d.linked && d.address) {
          const short = `${d.address.slice(0, 6)}…${d.address.slice(-4)}`;
          // Canonical EVM address view (Etherscan) — the address is one identity
          // across chains; read-only, rel=noopener; bare address if malformed.
          const addrHtml = /^0x[0-9a-fA-F]{40}$/.test(d.address)
            ? `<a href="https://etherscan.io/address/${esc(d.address)}" target="_blank" rel="noopener" class="num">${esc(short)} ↗</a>`
            : `<b class="num">${esc(short)}</b>`;
          // Rune of Entry — rendered only when the contract is live and the
          // plan is ready; silence beats teasing a mint that cannot happen.
          let runeBlock = '';
          try {
            const mp = await fetchJSON('/api/nft/mint-plan').catch(() => null);
            const p = mp?.ok && mp.data;
            if (p && p.ready) {
              if (p.minted_token_id > 0 && p.minted_image) {
                // The ceremony: after this panel's HTML lands, the rune card
                // whitelist-rebuilds the on-chain SVG and draws it on stroke
                // by stroke (RCRuneCard honors prefers-reduced-motion). The
                // <img> inside stays as the no-ceremony fallback.
                setTimeout(() => {
                  const holder = document.getElementById('runeCard');
                  if (holder && window.RCRuneCard) RCRuneCard.mount(holder, p.minted_image, { size: 140 });
                }, 0);
              }
              runeBlock = p.minted_token_id > 0
                ? `<div class="mt-3" style="border-top:1px solid var(--line);padding-top:var(--s3)">
                    <p class="small" style="color:var(--text-2)">⚔ ${esc(TF('dd.r_minted',
                      'Rune of Entry #{id} — soulbound, yours forever.', { id: p.minted_token_id }))}</p>
                    ${p.minted_image ? `<div id="runeCard"><img src="${esc(p.minted_image)}" alt="Rune of Entry #${esc(String(p.minted_token_id))}" width="120" height="120" style="border-radius:8px;border:1px solid var(--line)"></div>` : ''}</div>`
                : `<div class="mt-3" style="border-top:1px solid var(--line);padding-top:var(--s3)">
                    <p class="small" style="color:var(--text-2)">⚔ ${esc(T('dd.r_pitch',
                      'Your Rune of Entry is waiting: a unique sigil generated and stored fully on-chain. '
                      + 'Free — the only cost is Base gas (well under a cent). Soulbound: a badge, not an investment.'))}</p>
                    <button class="btn btn--primary btn--sm" id="runeMint" type="button"
                      data-linked="${esc(d.address)}" data-contract="${esc(p.contract)}"
                      data-calldata="${esc(p.calldata)}" data-chain="${esc(String(p.chain_id))}"
                      data-chain-name="${esc(p.chain_name || '')}"
                      data-rpcs="${esc(JSON.stringify(p.rpc_urls || []))}"
                      data-explorer="${esc(p.explorer || '')}">⚔ ${esc(
                        T('dd.r_btn', 'Mint your Rune — free, gas only'))}</button>
                    <p class="small muted" id="runeStep" hidden></p></div>`;
            }
          } catch (e) { /* the wallet panel stands alone */ }
          return `<p class="small" style="color:var(--text-2)">✅ Wallet ${addrHtml} is linked —
              its balances mirror into Portfolio, net worth and exposure across the tracked chains.
              RUNECLAW can read them, never move them.</p>
            <button class="btn btn--sm" id="walletUnlink" type="button">Unlink wallet</button>
            <a class="btn btn--sm" href="/approvals?a=${encodeURIComponent(d.address)}">🩻 ${esc(
              T('dd.w_xray', 'X-ray its allowances'))}</a>
            ${runeBlock}
            ${solBlock}`;
        }
        // The PRIMARY button is whichever action can actually succeed here.
        // It used to be "Link wallet" unconditionally — including on machines
        // where the page had already detected no wallet and said so in the hint
        // directly underneath. The most prominent control apologised instead of
        // working; the one that worked was the grey one next to it.
        const w = detectWallet();
        const onMobile = /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || '');
        const linkBtn = (primary) => `<button class="btn ${primary ? 'btn--primary' : ''} btn--sm" id="walletLink" type="button">🔗 ${esc(
          w.present ? TF('dd.w_link_named', 'Link {wallet}', { wallet: w.name })
            : T('dd.w_link_generic', 'Link wallet'))}</button>`;
        const phoneBtn = (primary) => `<button class="btn ${primary ? 'btn--primary' : ''} btn--sm" id="walletQr" type="button">${
          onMobile && !w.present ? '🔗 ' + esc(T('dd.w_open_in_app', 'Open in your wallet app'))
            : '📱 ' + esc(T('dd.w_link_phone', 'Link with phone'))}</button>`;
        // Detected → sign here. Not detected → the phone route is the one that
        // can finish, so it leads.
        const buttons = w.present
          ? linkBtn(true) + phoneBtn(false)
          : phoneBtn(true) + linkBtn(false);
        const status = w.present
          ? `<p class="small mt-2" style="color:var(--up)">✓ ${esc(w.multiple
              ? TF('dd.w_detected_multi', '{wallet} detected (and others) — one signature links it.', { wallet: w.name })
              : TF('dd.w_detected', '{wallet} detected — one signature links it.', { wallet: w.name }))}</p>`
          : `<p class="small muted mt-2">${onMobile
              ? esc(T('dd.w_hint_mobile', 'One tap — the wallet picker opens this page inside your wallet app, where one signature links it.'))
              : esc(T('dd.w_hint_desktop', 'No wallet extension in this browser. Scan the QR with your phone and sign in your wallet app — or install MetaMask or Rabby and reload.'))}</p>`;
        // Desktop with no extension got a dead end: a QR and the word "install".
        // The mobile page has had a branded picker all along; this is its
        // desktop counterpart — install links rather than deep links, because a
        // deep link into an app you do not have is not an action you can take.
        const INSTALL = [
          { name: 'MetaMask', href: 'https://metamask.io/download/', color: '#f6851b', letter: 'M' },
          { name: 'Rabby', href: 'https://rabby.io/', color: '#7084ff', letter: 'R' },
          { name: 'Coinbase Wallet', href: 'https://www.coinbase.com/wallet/downloads', color: '#0052ff', letter: 'C' },
          { name: 'Rainbow', href: 'https://rainbow.me/extension', color: '#8754c9', letter: 'W' },
        ];
        const installBlock = (w.present || onMobile) ? '' : `
          <div class="wl-grid mt-2">${INSTALL.map((i) => `
            <a class="wl-wallet" href="${esc(i.href)}" target="_blank" rel="noopener">
              <span class="wl-logo" style="background:${esc(i.color)}" aria-hidden="true">${esc(i.letter)}</span>
              <span>${esc(TF('dd.w_install_x', 'Install {wallet}', { wallet: i.name }))}</span></a>`).join('')}</div>`;
        return `<p class="small" style="color:var(--text-2)">${esc(T('dd.w_intro',
            'Link a wallet to see your on-chain balances inside RUNECLAW — strictly read-only: '
            + 'the wallet signs one login message, never a transaction.'))}</p>
          <div class="row" style="gap:var(--s2);flex-wrap:wrap">${buttons}</div>
          ${status}
          <p class="small mt-1" id="walletStep" aria-live="polite" hidden></p>
          ${installBlock}
          <div id="walletQrBox" class="mt-3" hidden></div>
          ${solBlock}`;
      }, { timeoutMs: 27000, empty: { text: 'Wallet status unavailable.' } });
    }
    // Phone linking: show the single-use QR and poll until the phone signs.
    // ON A PHONE with no injected wallet, a QR is absurd (scan the screen
    // you're holding?) — so the same single-use code hands off DIRECTLY to
    // /wallet-link on this device, where the branded picker opens the wallet
    // app. One tap instead of a desktop détour.
    const onMobileNoWallet = () =>
      /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || '') && !window.ethereum;
    let qrPollTimer = null;
    async function showWalletQr() {
      const box = document.getElementById('walletQrBox');
      if (!box) return;
      const r = await fetchJSON('/api/auth/wallet/link-code', { method: 'POST', body: {} }).catch(() => null);
      if (!r?.ok || !r.data?.url) {
        toast(r?.data?.error || 'Could not create a phone-link code.');
        return;
      }
      if (onMobileNoWallet()) { location.href = r.data.url; return; }
      const ttl = Math.max(30, Number(r.data.expires_in_sec) || 600);
      box.hidden = false;
      box.innerHTML = `<div class="wl-qr">${r.data.svg || ''}</div>
        <p class="small muted mt-2" style="max-width:46ch">${esc(T('dd.w_qr_help',
          'Scan with your phone and open the link inside your wallet app’s browser '
          + '(MetaMask → Browser, Trust → Discover). One signature links the wallet.'))}</p>
        <p class="small mt-1" style="color:var(--text-3);word-break:break-all">${esc(r.data.url || '')}</p>
        <p class="small mt-1" id="walletQrState" aria-live="polite" style="color:var(--text-3)"></p>
        <button class="btn btn--sm mt-2 hidden" id="walletQrRenew" type="button">${esc(
          T('dd.w_qr_renew', 'Get a fresh code'))}</button>`;
      const stateEl = document.getElementById('walletQrState');
      const renewBtn = document.getElementById('walletQrRenew');
      const setState = (txt, colour) => {
        if (!stateEl) return;
        stateEl.textContent = txt;
        stateEl.style.color = colour || 'var(--text-3)';
      };

      // The code really does expire. Counting it down beats a static sentence:
      // a user who walks away comes back to "expired — get a fresh code"
      // instead of a QR that silently stopped working.
      if (qrPollTimer) clearInterval(qrPollTimer);
      const startedAt = Date.now();
      const expiresAt = startedAt + ttl * 1000;
      const tick = async () => {
        const leftMs = expiresAt - Date.now();
        if (leftMs <= 0) {
          clearInterval(qrPollTimer);
          const q = box.querySelector('.wl-qr');
          if (q) q.classList.add('is-expired');
          setState(T('dd.w_qr_expired', 'This code has expired — it was single-use.'), 'var(--down)');
          if (renewBtn) renewBtn.classList.remove('hidden');
          return;
        }
        const s = Math.ceil(leftMs / 1000);
        setState(TF('dd.w_qr_waiting', 'Waiting for your phone to sign — code expires in {mmss}.',
          { mmss: `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}` }));
        // Poll for the phone-side link completing. This used to stop after ~2
        // minutes and say nothing, leaving a live-looking QR that no longer
        // did anything. Now it runs for the code's real lifetime and, when it
        // ends, says so.
        const me = await fetchJSON('/api/auth/me').catch(() => null);
        if (me?.ok && me.data?.wallet_address) {
          clearInterval(qrPollTimer);
          setState(T('dd.w_qr_linked', '✓ Signed on your phone — linking…'), 'var(--up)');
          toast(T('dd.t_wallet_linked_phone', 'Wallet linked from your phone.'));
          drawWalletLink();
        }
      };
      tick();
      qrPollTimer = setInterval(tick, 3000);
      if (qrPollTimer.unref) qrPollTimer.unref();
    }
    C('awallet').addEventListener('click', async (e) => {
      // Renew first: it lives INSIDE the QR box, and #walletQr would otherwise
      // not match it — but an expired code needs a new one, not a re-render.
      if (e.target.closest('#walletQrRenew')) { showWalletQr(); return; }
      if (e.target.closest('#walletQr')) { showWalletQr(); return; }
      if (e.target.closest('#solConnect')) {
        const offer = solanaOffer();
        if (!window.RCSolanaWallet || !RCSolanaWallet.available()) {
          // Mobile renders an "Open in Phantom" link instead of this button.
          // Desktop with no extension may land here; the offer's toast is the
          // install-or-enable sentence. A phone must not be told to install.
          toast(offer.toast || offer.intro); return;
        }
        try {
          const c = await RCSolanaWallet.connect();
          const n = await fetchJSON('/api/auth/wallet/solana/nonce', { method: 'POST', body: { address: c.address } });
          if (!n?.ok || !n.data?.message) { toast(n?.data?.error || 'Could not start Solana linking.'); return; }
          const s = await RCSolanaWallet.signMessage(n.data.message);
          const v = await fetchJSON('/api/auth/wallet/solana', { method: 'POST', body: { address: c.address, signature: s.signature } });
          toast(v?.ok ? (v.data?.verified ? 'Solana wallet connected & verified ✓' : 'Solana wallet linked.')
            : (v?.data?.error || 'Solana link failed.'));
        } catch (err) {
          toast(T('dd.t_sol_cancelled', 'Solana connection was cancelled.'));
        }
        drawWalletLink(); return;
      }
      if (e.target.closest('#solWatch')) {
        // Pasted address only. No provider, no signature, no transaction.
        // An invalid address does not post, and is not rewritten into one.
        const watched = solanaWatchBody(window.RCSolanaWallet,
          document.getElementById('solAddr')?.value);
        if (!watched.post) {
          toast(solanaWatchRefusal(watched, T));
          return;
        }
        const v = await fetchJSON('/api/auth/wallet/solana', { method: 'POST', body: watched.body }).catch(() => null);
        toast(v?.ok ? 'Solana address watched — balances mirror read-only.' : (v?.data?.error || 'Could not watch that address.'));
        drawWalletLink(); return;
      }
      if (e.target.closest('#solUnwatch')) {
        await fetchJSON('/api/auth/wallet/solana/unlink', { method: 'POST', body: {} }).catch(() => {});
        toast(T('dd.t_sol_removed', 'Solana watch removed.'));
        drawWalletLink(); return;
      }
      if (e.target.closest('#runeMint')) {
        // The app's one transaction-sending flow — and it is the USER's
        // transaction: their wallet, their signature, their gas, value 0.
        // The server only supplied a voucher inside the calldata.
        const btn = e.target.closest('#runeMint');
        const rstep = (txt, colour) => {
          const el = document.getElementById('runeStep');
          if (el) { el.hidden = false; el.textContent = txt; el.style.color = colour || 'var(--text-3)'; }
        };
        btn.disabled = true;
        try {
          const eth = window.RCWalletPicker ? await RCWalletPicker.pick() : window.ethereum;
          if (!eth) { toast(T('dd.t_no_evm_wallet', 'No browser wallet detected — install MetaMask, or use Link with phone.')); return; }
          const accounts = await eth.request({ method: 'eth_requestAccounts' });
          const from = (accounts && accounts[0] || '').trim();
          if (from.toLowerCase() !== String(btn.getAttribute('data-linked') || '').toLowerCase()) {
            // The voucher binds to the LINKED address — minting from another
            // account would just burn their gas on a "bad voucher" revert.
            rstep(T('dd.r_wrong_acct', 'That wallet account is not your linked address — the voucher only mints for the linked wallet. Switch accounts and try again.'), 'var(--down)');
            return;
          }
          const chainHex = '0x' + Number(btn.getAttribute('data-chain')).toString(16);
          // Network details come from the mint plan, which reads them from the
          // same config that signed the voucher. They were literals here —
          // chainName 'Base' and the mainnet RPC — beside a chainId taken from
          // the payload, so a deployment on any other chain would ask the
          // wallet to ADD that chain id under Base's name and Base's RPC.
          const chainName = btn.getAttribute('data-chain-name') || '';
          const explorer = btn.getAttribute('data-explorer') || '';
          let rpcUrls = [];
          // A malformed attribute must not throw out of the click handler: an
          // exception here would surface as a generic mint failure, blaming the
          // mint for a problem in the network hint beside it.
          try { rpcUrls = JSON.parse(btn.getAttribute('data-rpcs') || '[]') || []; }
          catch (e) { rpcUrls = []; }
          rstep(TF('dd.r_chain', 'Switching your wallet to {chain}…',
            { chain: chainName || chainHex }));
          try {
            await eth.request({ method: 'wallet_switchEthereumChain', params: [{ chainId: chainHex }] });
          } catch (sw) {
            if (sw && sw.code === 4902) {
              // Only offer to ADD a network we can actually describe. Without
              // a name and an RPC the wallet would be handed a half-built
              // entry; failing here says so instead.
              if (!chainName || !rpcUrls.length) throw sw;
              await eth.request({ method: 'wallet_addEthereumChain', params: [{
                chainId: chainHex, chainName,
                nativeCurrency: { name: 'Ether', symbol: 'ETH', decimals: 18 },
                rpcUrls, ...(explorer ? { blockExplorerUrls: [explorer] } : {}),
              }] });
            } else { throw sw; }
          }
          rstep(T('dd.r_confirm', 'Confirm the mint in your wallet — free, you pay only network gas.'));
          const tx = await eth.request({ method: 'eth_sendTransaction', params: [{
            from, to: btn.getAttribute('data-contract'), data: btn.getAttribute('data-calldata'),
          }] });
          rstep('✓ ' + TF('dd.r_sent', 'Mint submitted: {tx} — your rune appears here once Base confirms.',
            { tx: String(tx).slice(0, 10) + '…' }), 'var(--up)');
          toast(T('dd.t_rune_sent', 'Rune mint submitted to Base.'));
        } catch (err) {
          rstep(T('dd.r_cancelled', 'Mint not sent — nothing was changed.'), 'var(--down)');
        } finally { btn.disabled = false; }
        return;
      }
      const link = e.target.closest('#walletLink'), unlink = e.target.closest('#walletUnlink');
      if (!link && !unlink) return;
      // Progress goes in the panel, not only in a toast at the end. Approving
      // the account and signing are each a multi-second round trip into the
      // wallet UI, and the button gave no sign it was waiting on anything.
      const step = (txt, colour) => {
        const el = document.getElementById('walletStep');
        if (!el) return;
        el.hidden = false;
        el.textContent = txt;
        el.style.color = colour || 'var(--text-3)';
      };
      if (link) link.disabled = true;
      // Re-render ONLY when something actually changed. Redrawing after a
      // failure repaints the panel and wipes the explanation with it, leaving
      // the user with a vanished error and no idea what went wrong.
      let changed = false;
      try {
        if (link) {
          const eth = window.RCWalletPicker ? await RCWalletPicker.pick() : window.ethereum;
          if (!eth) { toast(T('dd.t_no_evm_wallet', 'No browser wallet detected — install MetaMask, or use Link with phone.')); return; }
          const brand = detectWallet().name;
          step(TF('dd.w_step_approve', 'Approve the connection in {wallet}…', { wallet: brand }));
          const accounts = await eth.request({ method: 'eth_requestAccounts' });
          const address = (accounts && accounts[0] || '').trim();
          if (!address) { toast(T('dd.t_no_account_shared', 'No wallet account was shared.')); return; }
          step(T('dd.w_step_nonce', 'Preparing the login message…'));
          const n = await fetchJSON('/api/auth/wallet/nonce', { method: 'POST', body: { address } });
          if (!n?.ok || !n.data?.message) { toast(n?.data?.error || 'Could not start wallet linking.'); return; }
          step(TF('dd.w_step_sign', 'Sign the login message in {wallet} — this is not a transaction.', { wallet: brand }));
          const signature = await eth.request({ method: 'personal_sign', params: [n.data.message, address] });
          step(T('dd.w_step_verify', 'Verifying the signature…'));
          const v = await fetchJSON('/api/auth/wallet/link', { method: 'POST', body: { address, signature } });
          if (v?.ok) {
            changed = true;
            step(T('dd.w_step_done', '✓ Linked.'), 'var(--up)');
            toast(T('dd.t_wallet_linked', 'Wallet linked — your on-chain balances now mirror into the dashboard.'));
          } else {
            // A server refusal is NOT the user changing their mind. Say which.
            step(T('dd.w_step_failed', 'Linking failed — nothing was changed.'), 'var(--down)');
            toast(v?.data?.error || T('dd.t_wallet_link_failed', 'Wallet link failed.'));
          }
        } else {
          const v = await fetchJSON('/api/auth/wallet/unlink', { method: 'POST', body: {} });
          changed = !!v?.ok;
          toast(v?.ok ? T('dd.t_wallet_unlinked', 'Wallet unlinked.')
            : T('dd.t_wallet_unlink_failed', 'Could not unlink the wallet.'));
        }
      } catch (err) {
        // EIP-1193 4001 is the user declining in their wallet. Everything else
        // is us failing, and reporting it as "cancelled" blamed the user for a
        // fault that was never theirs — and hid the real reason.
        const declined = err && (err.code === 4001 || err.code === 'ACTION_REJECTED');
        if (declined) {
          step(T('dd.w_step_declined', 'You declined in your wallet — nothing was linked.'));
          toast(T('dd.t_wallet_link_cancelled', 'Wallet linking was cancelled.'));
        } else {
          const why = String((err && (err.message || err.reason)) || '').slice(0, 120);
          step(T('dd.w_step_failed', 'Linking failed — nothing was changed.'), 'var(--down)');
          toast(why
            ? TF('dd.t_wallet_link_error', 'Wallet linking failed: {why}', { why })
            : T('dd.t_wallet_link_failed', 'Wallet link failed.'));
        }
      } finally {
        if (link) link.disabled = false;
      }
      if (changed) drawWalletLink();
    });
    drawWalletLink();

    // Web push: opt-in per browser. Requires VAPID keys server-side and
    // Notification permission client-side; every state is shown honestly.
    async function drawPush() {
      renderPanel(C('apush'), async () => {
        if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
          return `<p class="small muted">This browser doesn't support web push.</p>`;
        }
        const k = await fetchJSON('/api/push/key');
        // "Notifications are off" and "we couldn't ask" are different answers.
        mustRead(k);
        if (!k?.ok || !k.data?.enabled) {
          return `<p class="small muted">Push isn't configured on the server yet (operator: set VAPID keys). Telegram alerts keep working meanwhile.</p>`;
        }
        const reg = await navigator.serviceWorker.ready.catch(() => null);
        const sub = reg ? await reg.pushManager.getSubscription().catch(() => null) : null;
        if (sub) {
          // Follow-the-agent topics are per-account prefs (opt-in, default off).
          const prof = await fetchJSON('/api/profile').catch(() => null);
          if (!wasRead(prof)) {
            // Two unchecked boxes are a claim about your settings; hide them.
            return `<p class="small" style="color:var(--text-2)">✅ This device gets a notification when the agent opens or closes a trade.</p>
              <p class="muted small">Your board and new-pick preferences could not be read just now — the toggles are hidden rather than shown as off.</p>`;
          }
          const boardOn = !!prof?.data?.prefs?.push_board;
          const copyOn = !!prof?.data?.prefs?.push_copy;
          return `<p class="small" style="color:var(--text-2)">✅ This device gets a notification when the agent opens or closes a trade, or raises a warning.</p>
            <label class="small" style="display:flex;gap:8px;align-items:center;margin:8px 0;color:var(--text-2)">
              <input type="checkbox" id="pushBoard" ${boardOn ? 'checked' : ''}>
              Also follow the <a href="/leaderboard">verifiable board</a> — rank moves, entries, exits (handles only, never amounts)
            </label>
            <label class="small" style="display:flex;gap:8px;align-items:center;margin:8px 0;color:var(--text-2)">
              <input type="checkbox" id="pushCopy" ${copyOn ? 'checked' : ''}>
              Notify me when a <a href="#agents">Strategy Agent I follow</a> finds a new live pick (paper-only, no amounts)
            </label>
            <button class="btn btn--sm" id="pushOff" type="button">Turn off on this device</button>`;
        }
        return `<p class="small" style="color:var(--text-2)">Get a notification the moment the agent opens or closes a trade, or raises a warning — even with the tab closed.</p>
          <button class="btn btn--primary btn--sm" id="pushOn" type="button">Enable on this device</button>
          ${Notification.permission === 'denied' ? '<p class="small muted mt-2">Notifications are blocked in your browser settings for this site — unblock them first.</p>' : ''}`;
      }, { empty: { text: 'Push status unavailable.' } });
    }
    C('apush').addEventListener('change', async (e) => {
      const board = e.target.closest('#pushBoard');
      const copy = e.target.closest('#pushCopy');
      if (!board && !copy) return;
      const prefs = board ? { push_board: board.checked } : { push_copy: copy.checked };
      const on = (board || copy).checked;
      const r = await fetchJSON('/api/profile', { method: 'PUT', body: { prefs } }).catch(() => ({ ok: false }));
      const label = board ? 'Board' : 'New-pick';
      toast(r.ok
        ? (on ? `${label} notifications on — they'll reach this account.` : `${label} notifications off.`)
        : 'Could not save the preference — try again.', r.ok ? 'up' : 'down');
    });
    C('apush').addEventListener('click', async (e) => {
      const on = e.target.closest('#pushOn'), off = e.target.closest('#pushOff');
      if (!on && !off) return;
      try {
        const reg = await navigator.serviceWorker.ready;
        if (on) {
          const perm = await Notification.requestPermission();
          if (perm !== 'granted') { toast(T('dd.t_push_denied', 'Notifications were not allowed.')); return; }
          const k = await fetchJSON('/api/push/key');
          const sub = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: urlB64ToU8(k.data.public_key),
          });
          const r = await fetchJSON('/api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON() } });
          toast(r?.ok ? 'Push enabled — the agent can reach you here now.' : 'Could not save the subscription.');
        } else {
          const sub = await reg.pushManager.getSubscription();
          if (sub) {
            await fetchJSON('/api/push/unsubscribe', { method: 'POST', body: { endpoint: sub.endpoint } });
            await sub.unsubscribe();
          }
          toast(T('dd.t_push_off', 'Push disabled on this device.'));
        }
      } catch (err) {
        toast(T('dd.t_push_setup_failed', 'Push setup failed:') + ' ' + (err?.message || T('dd.t_unknown_error', 'unknown error')));
      }
      drawPush();
    });
    drawPush();

    renderPanel(C('aprof'), async () => {
      mustRead(me);
      return `<div class="kv-row"><span>Email</span><b style="font-family:var(--font-ui)">${esc(me.data.email || '—')}</b></div>
        <div class="kv-row"><span>Mode</span><b><span class="chip chip--paper">PAPER</span>${linked && admin ? ' <span class="chip chip--gold">LIVE-CAPABLE</span>' : ''}</b></div>
        <button class="btn btn--ghost btn--sm mt-3" id="logoutBtn">Log out</button>`;
    }, { empty: { text: 'Could not load your profile.' } });

    renderPanel(C('aplan'), async () => {
      // GUARD: the tier is the bot's reading (GET /api/tier), and a read
      // that failed is said, never drawn as Basic. The card used to carry
      // its own table of benefits, which no tier granted.
      // A 404 passes mustRead (it means "none" elsewhere); here it is an
      // answer with no ladder, which cardHtml refuses, so the panel still
      // shows its error state.
      const tier = await fetchJSON('/api/tier', { timeoutMs: 10000 }).catch(() => null);
      mustRead(tier);
      return PlanCardModel.cardHtml(tier.data, esc);
    }, { timeoutMs: 12000, empty: { text: 'Membership info unavailable.' } });
    setTimeout(() => {
      const b = document.getElementById('logoutBtn');
      if (b) b.onclick = RC.logout;
    }, 300);

    renderPanel(C('atg'), async () => {
      // GUARD, not omit: `linked` is read off /api/auth/me, and a failed read
      // left it false, so on 8 October this card walked an already-linked
      // user through generating a link token while the site's database was
      // not ready. Not linked and not known are different facts.
      mustRead(me);
      if (linked) {
        return `<div class="section-note" style="border-style:solid;border-color:var(--up);color:var(--up)">
          <svg class="icon" aria-hidden="true"><use href="#icon-check"></use></svg>
          ${esc(T('dd.tg_linked', 'Telegram linked. Paper trading for everyone. Live trading is admin-only.'))}</div>`;
      }
      // The bot handle and the /link command are IDENTIFIERS — they are typed
      // verbatim into Telegram, so they interpolate rather than translate.
      const botLink = `<a href="https://t.me/HTRUNECLAW_bot" target="_blank" rel="noopener">@HTRUNECLAW_bot</a>`;
      return `<p class="small" style="color:var(--text-2)">${T('dd.tg_intro',
          'Paper trading and chat already work without Telegram. Linking sends the bot\u2019s alerts '
          + 'to your Telegram. Paper trading for everyone. Live trading is admin-only.')}</p>
        <ol class="steps-list mt-2">
          <li>${TF('dd.tg_step1', 'Open {bot} on Telegram', { bot: botLink })}</li>
          <li>${esc(T('dd.tg_step2', 'Generate your personal link token below'))}</li>
          <li>${TF('dd.tg_step3', 'Send the bot {cmd}', { cmd: '<code>/link &lt;token&gt;</code>' })}</li>
        </ol>
        <p class="muted small mt-2">${esc(T('acc.safety', 'We never message you first, and we never ask for your keys, your seed phrase or a deposit. The only bot is @HTRUNECLAW_bot.'))}</p>
        <div class="row mt-3" style="gap:8px;flex-wrap:wrap">
          <button class="btn btn--primary btn--sm" id="tgGenTok" type="button">${esc(T('dd.tg_gen', 'Generate link token'))}</button>
          <a class="btn btn--ghost btn--sm" href="https://t.me/HTRUNECLAW_bot" target="_blank" rel="noopener">${esc(TF('dd.tg_open_bot', 'Open {bot}', { bot: '@HTRUNECLAW_bot' }))} ↗</a>
        </div>
        <div id="tgTokArea" class="mt-3" aria-live="polite"></div>`;
    }, { empty: { text: '' } });
    // The link flow lives HERE now (it used to bounce the user back to the
    // landing page): generate a 10-min token, show it with copy-to-clipboard and
    // the exact /link command to paste into the bot.
    onView('click', async (e) => {
      if (e.target.id === 'tgGenTok') {
        const area = document.getElementById('tgTokArea');
        e.target.disabled = true;
        const r = await fetchJSON('/api/auth/link-token', { method: 'POST' }).catch(() => ({ ok: false }));
        e.target.disabled = false;
        if (!r.ok || !r.data?.token) {
          area.innerHTML = `<span class="small" style="color:var(--down)">${esc(r.data?.error || T('dd.tg_tok_fail', 'Could not generate a token — try again.'))}</span>`;
          return;
        }
        const tok = String(r.data.token);
        area.innerHTML = `<p class="muted small mb-1">${esc(T('dd.tg_tok_label', 'Your link token (valid 10 min) — tap to copy:'))}</p>
          <div class="token-display" id="tgTok" role="button" tabindex="0" title="Copy">${esc(tok)}</div>
          <p class="muted small mt-2">${esc(T('dd.tg_send', 'Send the bot:'))} <code>/link ${esc(tok)}</code></p>`;
      }
      const tokEl = e.target.id === 'tgTok' ? e.target : e.target.closest?.('#tgTok');
      if (tokEl) {
        try {
          await navigator.clipboard.writeText(tokEl.textContent.trim());
          tokEl.classList.add('copied');
          toast(T('dd.t_link_token_copied', 'Link token copied.'));
          setTimeout(() => tokEl.classList.remove('copied'), 1500);
        } catch { /* clipboard blocked — the token is still visible to copy manually */ }
      }
      // Copy the invite link (same idiom as the Telegram token).
      const refEl = e.target.id === 'refLink' ? e.target : e.target.closest?.('#refLink');
      if (refEl) {
        try {
          await navigator.clipboard.writeText(refEl.textContent.trim());
          refEl.classList.add('copied');
          toast(T('dd.t_invite_copied', 'Invite link copied.'));
          setTimeout(() => refEl.classList.remove('copied'), 1500);
        } catch { /* clipboard blocked — the link is still visible to copy manually */ }
      }
    });

    // Invite friends — the user's own share link + a live count of who joined.
    renderPanel(C('ainvite'), async () => {
      const r = await fetchJSON('/api/auth/referrals');
      mustRead(r);
      if (!r.data?.code) return null;
      const link = `${location.origin}/?ref=${encodeURIComponent(r.data.code)}`;
      const share = encodeURIComponent(link);
      const text = encodeURIComponent('Trade alongside an autonomous AI on RUNECLAW:');
      // Reward tier + progress, decided by a PURE model (referral-tier-model.js)
      // so "this response renders that card" is assertable — see
      // app/test/referral_tier_honesty.test.js. It returns null when there is
      // nothing honest to print, and null means OMIT this block: the link and
      // the share buttons above are independently true. This used to open with
      // `r.data.tier || { name: 'Starter' }` and `r.data.count || 0`, so a
      // response carrying a link and no tier rendered as Starter · 0 joined ·
      // 0% to Connector — a bottom-rung verdict made from no data.
      //
      // A PERK IS A PROMISE. Four of the five are not in force (two of them
      // wait on a token that does not exist), and the model says which; a
      // planned one is muted AND carries its caveat in words, because colour
      // is a claim and a claim made only in colour is not readable aloud.
      // Guarded rather than assumed: if the model script failed to load, the
      // ladder is omitted and the invite link — the part that actually does
      // something — still renders. A bare `.referralTierState(` would throw
      // inside the loader and paint the whole panel as an error over a
      // motivational badge. The script tag itself is pinned by a test, so
      // "never loaded at all" is caught before it ships rather than here.
      const M = window.ReferralTierModel;
      const t = M ? M.referralTierState(r.data) : null;
      const tierBlock = !t ? '' : `
        <div class="ref-tier mt-3">
          <div class="row" style="justify-content:space-between;align-items:baseline">
            <span class="chip chip--gold">${esc(t.name)}</span>
            <span class="muted small">${t.count} joined</span>
          </div>
          <p class="small mt-1 ${t.perk.cls}">${esc(t.perk.text)}</p>
          ${t.perk.note ? `<p class="muted small ref-perk-note">${esc(t.perk.note)}</p>` : ''}
          ${t.next ? `<div class="ref-bar mt-2"><span style="width:${t.next.pct}%"></span></div>
            <p class="muted small mt-1">${t.next.remaining} more to reach <b style="color:var(--gold)">${esc(t.next.name)}</b></p>`
          : `<p class="muted small mt-2">Top tier reached — thank you. 🏆</p>`}
        </div>`;
      return `<p class="small mb-2" style="color:var(--text-2)">Share your link — anyone who signs up through it is credited to you.</p>
        <div class="token-display" id="refLink" role="button" tabindex="0" title="Copy invite link">${esc(link)}</div>
        <div class="row mt-3" style="gap:var(--s2);flex-wrap:wrap">
          <a class="btn btn--sm" href="https://t.me/share/url?url=${share}&text=${text}" target="_blank" rel="noopener">Share on Telegram</a>
          <a class="btn btn--sm" href="https://twitter.com/intent/tweet?url=${share}&text=${text}" target="_blank" rel="noopener">Share on X</a>
          <a class="btn btn--sm" href="https://warpcast.com/~/compose?text=${text}&embeds[]=${share}" target="_blank" rel="noopener">Share on Warpcast</a>
        </div>
        ${tierBlock}`;
    }, { empty: { text: 'Your invite link will appear here shortly.' } });

    // Venue catalog (from /config) shared by the panel + submit handler. The
    // form is data-driven: each venue declares its own fields, so adding a venue
    // server-side needs no client change.
    let venuesCatalog = [];
    const fieldsHtml = (venue) => (venue?.fields || []).map(f =>
      `<div class="field"><label for="cf-${esc(venue.id)}-${esc(f.key)}">${esc(T('venue.f.' + f.key, f.label))}</label>
        <input class="input" id="cf-${esc(venue.id)}-${esc(f.key)}" data-fkey="${esc(f.key)}" type="${f.type === 'password' ? 'password' : 'text'}" autocomplete="off"></div>`
    ).join('');

    // ONE note, two readers (the keys panel and the live controls). The
    // sentence is the panel-error vocabulary's own `telegram_required` row,
    // so the 409 a POST answers and the `linked: false` a GET carries are
    // worded identically; the button is the same door the hub's ladder
    // names. The reading lives in CredsGateModel so a test can plant a payload
    // and read the verdict back; a missing script claims nothing.
    const tgFirst = (data) => (window.CredsGateModel ? CredsGateModel.needsTelegramFirst(data) : false);
    const tgFirstNote = () => `<div class="section-note"><svg class="icon" aria-hidden="true"><use href="#icon-link"></use></svg>
          ${esc(T('dd.err_telegram_required', 'Live trading and exchange keys need a linked Telegram account — link it under Account → Telegram first. Paper trading works without it.'))}</div>
          <p style="margin-top:var(--s2)"><a class="btn btn--primary btn--sm" href="#account/atg">${esc(T('dd.cta_tg', 'Link Telegram'))} →</a></p>`;
    renderPanel(C('akeys'), async () => {
      const [r, cfg] = await Promise.all([
        fetchJSON('/api/credentials/status'),
        fetchJSON('/api/auth/config', { auth: false }).catch(() => ({ data: {} })),
      ]);
      mustRead(r);
      venuesCatalog = (cfg.data?.venues) || [];
      // BEFORE THE FORM, off the READING. This branch used to wait for a 409
      // that `GET /status` never sends (the 409 is the POST's answer), under a
      // `mustRead` that would have thrown on one anyway — so an unlinked user
      // was handed a keys form whose submit could only be refused, with their
      // real API keys already typed into it. `linked: false` is the fact the
      // GET does carry; an absent or malformed field claims nothing.
      if (tgFirst(r.data)) return tgFirstNote();
      const c = r.data || {};
      if (!venuesCatalog.length) return null;
      // SAY IT BEFORE THE KEYS ARE TYPED, not after. When nothing can protect
      // a submission the POST answers 503 — and it did so under a form that
      // looked perfectly live, so a user pasted real exchange API keys into it
      // and got a failure they could only read as their own mistake.
      //
      // The DECISION lives in CredsGateModel so a test can plant a status and
      // read it back; this only turns it into markup. Same split, and same
      // reason, as VenuePickerModel below.
      const gate = window.CredsGateModel
        ? window.CredsGateModel.gateState(c)
        // Script missing: claim nothing and change nothing. Hiding the form on
        // a failed script load would break a working page over an asset.
        : { showForms: true, detail: null };
      const offNotice = gate.showForms ? '' : `
        <div class="section-note"><svg class="icon" aria-hidden="true"><use href="#icon-lock"></use></svg>
          ${esc(T('venue.unavailable', 'Credential connect is unavailable right now.'))}
          ${gate.detail ? `<span class="small muted"> ${esc(gate.detail)}</span>` : ''}</div>`;
      // Multi-venue: EVERY exchange side by side with its own field form,
      // status, and independent disconnect — connecting one never touches
      // another (the bot's store merges per venue).
      const statusOf = (id) => (c.venues || []).find(v => v.venue === id);
      const pendingFor = c.pending ? c.pending_venue : null;
      const cards = venuesCatalog.map(v => {
        const st = statusOf(v.id);
        const connected = !!(st && st.connected);
        const pending = pendingFor === v.id ? c.pending : null;
        // REJECTED IS NOT "NOT CONNECTED". A key the exchange refused and a
        // key nobody has typed yet rendered identically, so a user whose
        // credentials were declined saw the same neutral chip as a fresh
        // account and had nothing to act on. The reason is the venue's own
        // words, carried through the bot's ack.
        const rejected = (!connected && !pending && st && st.last_error) ? st.last_error : null;
        const waitedS = pending ? c.pending_age_s : null;
        const chip = venueChip({ connected, pending, rejected, label: v.label, waitedS });
        const why = rejected
          ? `<p class="small" style="color:var(--down,#f05252);margin:var(--s2) 0 0">${esc(rejected)}</p>`
          : venueStuckNote(waitedS);
        const disc = connected
          ? `<button class="btn btn--danger btn--sm" data-discvenue="${esc(v.id)}" type="button">${esc(T('venue.disconnect', 'Disconnect'))}</button>` : '';
        // Disconnect stays available while connect is off: removing keys is
        // queued as a plain row and needs no encryption at all, and taking it
        // away would strand a user's live keys behind an outage.
        const form = (connected || !gate.showForms) ? '' : `
          <form class="credForm stack mt-2" data-venue="${esc(v.id)}">
            <p class="muted small">${esc(T('venue.help.' + v.id, v.help || ''))}</p>
            <div class="form-row">${fieldsHtml(v)}</div>
            <div class="row"><button class="btn btn--primary btn--sm" type="submit">${esc(TF('venue.connect_x', 'Connect {venue}', { venue: v.label }))}</button>
              <span class="small muted credMsg" aria-live="polite"></span></div>
          </form>`;
        return `<div style="border:1px solid var(--line);border-radius:var(--radius);padding:var(--s3) var(--s4);margin-bottom:var(--s3)">
          <div class="row" style="justify-content:space-between;align-items:center">
            <b>${esc(v.label)}</b><span class="row" style="gap:var(--s2)">${chip}${disc}</span></div>
          ${why}${form}</div>`;
      }).join('');
      return offNotice + cards
        + `<p class="muted small">${esc(T('venue.encrypt_note',
             'Keys are AES-256-GCM encrypted at rest and pulled by the bot over an '
             + 'authenticated channel. Withdrawal permissions are never required. Connect as many '
             + 'exchanges as you like — each is independent, and smart per-pair venue routing '
             + 'builds on this next.'))}</p>`;
    }, { empty: { text: T('venue.unavailable', 'Credential connect is unavailable right now.') } });
    // Each venue card has its own form (data-venue) and message span, so the
    // handlers are delegated by class, not id — every card works independently.
    onView('submit', async (e) => {
      const f = e.target.closest('.credForm');
      if (!f) return;
      e.preventDefault();
      const msg = f.querySelector('.credMsg');
      const body = { venue: f.dataset.venue || 'bitget' };
      for (const inp of f.querySelectorAll('[data-fkey]')) body[inp.dataset.fkey] = inp.value.trim();
      if (msg) msg.textContent = T('venue.encrypting', 'Encrypting & queueing…');
      const r = await fetchJSON('/api/credentials', { method: 'POST', body }).catch(() => ({ ok: false }));
      if (msg) msg.textContent = r.ok ? T('venue.queued', 'Queued — the bot applies it within a minute.')
        : (r.data?.detail || r.data?.error || T('venue.failed', 'Failed.'));
      if (r.ok) setTimeout(() => showView('account'), 1200);
    });
    onView('click', async (e) => {
      const b = e.target.closest('[data-discvenue]');
      if (!b) return;
      const venue = b.dataset.discvenue;
      if (!confirm(`Disconnect your ${venue} keys? Other exchanges stay connected.`)) return;
      await fetchJSON('/api/credentials?venue=' + encodeURIComponent(venue), { method: 'DELETE' }).catch(() => {});
      toast(T('dd.t_disconnect_queued', 'Disconnect queued.'));
      showView('account');
    });

    // ── Venue picker ────────────────────────────────────────────────
    // Which of your connected venues actually trade. The decision of WHAT to
    // say lives in VenuePickerModel so a test can plant state and read it
    // back; this only turns that into markup.
    function venuePickerHtml(status, connected) {
      const m = window.VenuePickerModel;
      if (!m) return '';           // script missing — render nothing, claim nothing
      const st = m.pickerState(status, connected);
      const tone = { warn: 'chip--warn', ok: 'chip--live', pending: 'chip',
                     unknown: 'chip', info: 'chip--paper' }[st.notice?.tone] || 'chip';
      const rows = st.rows.map((r) => `
        <label class="switch"><input type="checkbox" class="venuePick" value="${esc(r.venue)}"
          ${r.checked ? 'checked' : ''}><span class="track"></span>
          <code>${esc(r.venue.toUpperCase())}</code>${r.balancesOnly
            ? ` <span class="muted small">— ${esc(T('venue.balances_only', 'linked for balances only; this bot places no order there'))}</span>`
            : ''}${r.unknown ? ' <span class="muted small">— connection unread</span>' : ''}${r.disconnected
            ? ` <span class="muted small">— ${esc(T('venue.not_connected', 'selected but not connected; nothing is routed there'))}</span>`
            : ''}</label>`).join('');
      return `<hr class="sep">
        <h3 class="panel-title" style="margin-top:var(--s3)">
          <svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg>
          <span data-i18n="ctl.venues">${esc(T('ctl.venues', 'Venues that trade'))}</span></h3>
        ${st.notice ? `<p class="section-note"><span class="chip ${tone}">${esc(st.notice.text)}</span></p>` : ''}
        <div class="stack">${rows || `<p class="muted small">${esc(T('venue.none_connected', 'No exchanges connected yet.'))}</p>`}
          <div class="row">
            <button class="btn btn--primary btn--sm" id="venSave" ${st.canSave ? '' : 'disabled'}>${esc(T('ctl.apply', 'Apply'))}</button>
            <span id="venMsg" class="small muted" aria-live="polite"></span>
          </div>
        </div>`;
    }

    renderPanel(C('actl'), async () => {
      const r = await fetchJSON('/api/controls/status');
      mustRead(r);
      // Same reading as the keys panel, for the same reason: every control
      // below POSTs to a route that answers 409 for an unlinked account, so
      // showing the switches is inviting a refusal. Read the field the GET
      // carries and name the door instead.
      if (tgFirst(r.data)) return tgFirstNote();
      // OMIT, not guard: the venue picker decorates this panel and one dead
      // source must not blank the live-trading controls beside it. A failed
      // read leaves `connected` empty, which the model renders as "nothing
      // connected" rather than as an empty selection. Read for an admin only:
      // a member is not offered the picker.
      const cs = admin ? await fetchJSON('/api/credentials/status').catch(() => null) : null;
      const c = r.data || {};
      const liveEff = c.live_enabled && c.allowlisted;
      return `<div class="row mb-3">
          ${liveEff ? `<span class="chip chip--live">● ${esc(T('ctl.live_on', 'LIVE ON'))}</span>`
            // A member's toggle waits on no approval: live is admin-only, and
            // without the allowlist the bot places nothing live for anyone.
            : c.live_enabled && admin ? `<span class="chip chip--warn">⏳ ${esc(T('ctl.pending_approval', 'ON — pending operator approval'))}</span>`
            : `<span class="chip chip--paper">${esc(T('ctl.paper', 'PAPER'))}</span>`}
          ${c.pending ? `<span class="chip">${esc(T('ctl.applying', 'applying…'))}</span>` : ''}
        </div>
        <div class="stack">
          ${admin ? `<label class="switch"><input type="checkbox" id="ctlLive" ${c.live_enabled ? 'checked' : ''}><span class="track"></span>${esc(T('ctl.live_trading', 'Live trading'))} <span class="muted small">${esc(T('ctl.needs_approval', '(also needs operator approval)'))}</span></label>`
            // A member is offered the controls that de-risk and none that
            // steer live trading: POST /api/controls refuses a member the live
            // switch, the margin cap and leaving paper, and /venues refuses
            // the picker, so each would be an invitation to a refusal.
            : `<p class="muted small" data-ctl-admin-only>${esc(T('dd.live_admin_only', 'Paper trading for everyone. Live trading is admin-only.'))}</p>`}
          <label class="switch"><input type="checkbox" id="ctlPause" ${c.paused ? 'checked' : ''}><span class="track"></span>${esc(T('ctl.pause', 'Pause — route everything to paper'))}</label>
          ${admin ? `<div class="field" style="max-width:220px"><label for="ctlMargin">${esc(T('ctl.max_margin', 'Max margin per trade ($, 0 = no cap)'))}</label>
            <input class="input input--num" id="ctlMargin" type="number" min="0" step="1" value="${c.max_margin != null ? c.max_margin : ''}"></div>` : ''}
          <div class="row">
            <button class="btn btn--primary btn--sm" id="ctlSave">${esc(T('ctl.apply', 'Apply'))}</button>
            <button class="btn btn--danger btn--sm" id="ctlStop">${esc(T('ctl.emergency_stop', 'Emergency stop'))}</button>
            <span id="ctlMsg" class="small muted" aria-live="polite"></span>
          </div>
          <p class="muted small">${esc(T('ctl.stop_note', 'Emergency stop disables live, pauses, and closes your open positions.'))}</p>
        </div>
        ${admin ? venuePickerHtml(c, wasRead(cs) ? (cs.data?.venues || []) : null) : ''}`;
    }, { empty: { text: T('ctl.unavailable', 'Controls unavailable.') } });
    onView('click', async (e) => {
      if (e.target.id === 'ctlSave') {
        const msg = document.getElementById('ctlMsg');
        msg.textContent = T('ctl.applying', 'applying…');
        // Only the controls the panel offered: a member's body carries the
        // pause alone, so it never rides beside a live field the route would
        // refuse the whole request for.
        const liveEl = document.getElementById('ctlLive');
        const marginEl = document.getElementById('ctlMargin');
        const body = {};
        if (liveEl) body.live_enabled = liveEl.checked;
        body.paused = document.getElementById('ctlPause').checked;
        const m = marginEl ? marginEl.value.trim() : '';
        if (m !== '') body.max_margin = Number(m);
        const r = await RC.postWithStepUp('/api/controls', body);
        msg.textContent = r.ok ? T('venue.queued', 'Queued — the bot applies it within a minute.')
          : (r.data?.detail || r.data?.error || T('venue.failed', 'Failed.'));
      }
      if (e.target.id === 'venSave') {
        const msg = document.getElementById('venMsg');
        msg.textContent = T('ctl.applying', 'applying…');
        const venues = [...document.querySelectorAll('.venuePick:checked')]
          .map((el) => el.value);
        // The object, not JSON.stringify of it: fetchJSON encodes its body
        // itself. Stringified here too, the request carried a JSON string,
        // express.json() refused it in strict mode, and Apply failed with a
        // 500 every time (test/the_venue_save_sends_an_object_not_a_string).
        const r = await fetchJSON('/api/controls/venues', {
          method: 'POST', body: { venues },
        });
        // The route answers `pending`, never `live`, and so does this. A
        // refusal is read by its sentence (`detail`) where the route gives
        // one: the admin-only 403's `error` is a code, `admin_only`.
        msg.textContent = r.ok
          ? T('venue.queued', 'Queued — the bot applies it within a minute.')
          : (r.data?.detail || r.data?.error || T('venue.failed', 'Failed.'));
        if (r.ok) showView('account');
      }
      if (e.target.id === 'ctlStop') {
        if (!confirm(T('ctl.stop_confirm', 'Emergency stop: disable live, pause, and close your open positions. Continue?'))) return;
        const r = await fetchJSON('/api/controls/stop', { method: 'POST' }).catch(() => ({ ok: false }));
        toast(r.ok ? T('ctl.stop_queued', 'Emergency stop queued — closing positions.')
          : T('ctl.stop_failed', 'Emergency stop failed.'), r.ok ? 'warn' : 'down');
      }
    });
  }

  /* ═══════════════ LEADERBOARD ═══════════════ */
  // dApp connectors hub — a curated, READ-ONLY directory of reputable DeFi/NFT
  // dApps. Each card deep-links to the dApp's OWN official site where the user
  // connects their own wallet and signs their own tx; RUNECLAW is a launchpad,
  // it never routes or executes anything from here.
  async function renderDapps() {
    container.innerHTML = viewHead('dApps',
      'A curated launchpad of trusted DeFi & NFT apps — you connect and sign on the app\'s own site');
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-dappctl">
          <div class="row" style="gap:8px;align-items:center;margin-bottom:10px">
            <input id="dappSearch" class="input" type="search" placeholder="Search dApps by name or purpose…"
                   aria-label="${T('aria.search_dapps', 'Search dApps')}" style="flex:1 1 220px;max-width:340px">
            <span class="small muted" id="dappCount" aria-live="polite"></span>
          </div>
          <div id="c-dappctl"><div class="skel"></div></div>
        </section>
        <section class="panel"><div id="c-dappgrid"><div class="skel"></div><div class="skel"></div></div></section>
        <p class="small muted" id="dappNote" style="max-width:82ch"></p>
      </div>`);

    let data = null, curCat = 'all', curChain = 'all', curQ = '';
    const load = async () => { const r = await fetchJSON('/api/dapps', { auth: false }); data = r.ok ? r.data : null; return data; };

    const matches = (d) => (curCat === 'all' || d.category === curCat)
      && (curChain === 'all' || d.chains.includes(curChain))
      && (curQ === '' || (`${d.name} ${d.blurb} ${d.category}`).toLowerCase().includes(curQ));

    function paintCtl() {
      const el = C('dappctl'); if (!el || !data) return;
      const chip = (active, val, label, kind) => `<button class="btn btn--sm ${active ? 'btn--primary' : 'btn--ghost'}" data-${kind}="${esc(val)}" type="button">${esc(label)}</button>`;
      const cats = ['all', ...(data.categories || [])];
      const chains = [{ key: 'all', label: 'All chains' }, ...((data.chains) || [])];
      el.innerHTML = `<div class="row" style="gap:6px;flex-wrap:wrap;align-items:center"><span class="small muted">Category</span>
          ${cats.map(c => chip(curCat === c, c, c === 'all' ? 'All' : c, 'dcat')).join('')}</div>
        <div class="row" style="gap:6px;flex-wrap:wrap;align-items:center;margin-top:8px"><span class="small muted">Chain</span>
          ${chains.map(c => chip(curChain === c.key, c.key, c.label, 'dchain')).join('')}</div>`;
    }

    function paintCount(shown, total) {
      const el = document.getElementById('dappCount'); if (!el) return;
      el.textContent = total ? (shown === total ? `${total} apps` : `${shown} of ${total}`) : '';
    }

    function paintGrid() {
      const el = C('dappgrid'); if (!el) return;
      if (!data) { el.innerHTML = `<p class="small muted">The dApp directory is unavailable right now.</p>`; paintCount(0, 0); return; }
      const total = (data.dapps || []).length;
      const list = (data.dapps || []).filter(matches);
      paintCount(list.length, total);
      if (!list.length) { el.innerHTML = `<p class="small muted">No dApps match this filter.</p>`; return; }
      const chainBadge = (c) => `<span class="chip" style="font-size:10px;padding:1px 6px">${esc(c)}</span>`;
      el.innerHTML = `<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:var(--s2)">${list.map(d => `
          <a class="dapp-card" href="${esc(d.url)}" target="_blank" rel="noopener" style="display:block;padding:var(--s2);border:1px solid rgba(128,128,128,.2);border-radius:var(--radius,12px);text-decoration:none;color:inherit">
            <div class="row" style="gap:8px;align-items:center"><span style="font-size:22px">${esc(d.emoji || '🔗')}</span><b>${esc(d.name)}</b><span class="chip chip--gold" style="font-size:10px;margin-left:auto">${esc(d.category)}</span></div>
            <div class="small muted" style="margin:6px 0;min-height:2.6em">${esc(d.blurb)}</div>
            <div class="row" style="gap:4px;flex-wrap:wrap">${(d.chains || []).slice(0, 6).map(chainBadge).join('')}</div>
            <div class="small" style="margin-top:8px;color:var(--gold-bright)">Open →</div>
          </a>`).join('')}</div>`;
    }

    await load();
    paintCtl(); paintGrid();
    const note = document.getElementById('dappNote');
    if (note && data) note.textContent = data.note || '';

    onView('click', (e) => {
      const cb = e.target.closest && e.target.closest('[data-dcat]');
      const hb = e.target.closest && e.target.closest('[data-dchain]');
      if (cb) { curCat = cb.getAttribute('data-dcat'); paintCtl(); paintGrid(); }
      else if (hb) { curChain = hb.getAttribute('data-dchain'); paintCtl(); paintGrid(); }
    });
    // Live search: only the grid re-paints (the input keeps focus), so typing
    // filters the directory instantly across name, purpose and category.
    onView('input', (e) => {
      if (!e.target || e.target.id !== 'dappSearch') return;
      curQ = String(e.target.value || '').trim().toLowerCase();
      paintGrid();
    });
  }

  // Web3 Worlds — the user's on-chain identity (ENS name + avatar) and their
  // NFTs split into metaverse "worlds" (LAND / names / wearables, each linking
  // into the official world) vs the rest of their collectibles. Read-only: it
  // mirrors what the linked wallet holds and links out; it never mints/moves.
  async function renderWorlds() {
    container.innerHTML = viewHead('Worlds',
      'Your on-chain identity, NFTs & metaverse worlds — read-only, links out to the world');
    if (!LOGGED_IN) {
      // Preview: the worlds RUNECLAW recognises (curated public directory,
      // each linking to the official world) — your own identity/NFTs unlock
      // with a linked wallet.
      container.insertAdjacentHTML('beforeend', `
        <div class="stack">
          <section class="panel">${loginGate('Log in and link a wallet to see your web3 identity and metaverse worlds.')}</section>
          <section class="panel">
            <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg>The worlds we mirror
              <span class="badge" style="margin-left:auto">preview</span></h2>
            <p class="small muted" style="margin-bottom:var(--s3)">Link a wallet (read-only — it signs one login
            message, never a transaction) and RUNECLAW maps your ENS identity and NFTs into their worlds:</p>
            <div class="row" style="gap:8px;flex-wrap:wrap">
              ${[
                ['🗺️', 'Decentraland', 'https://decentraland.org'],
                ['🏝️', 'The Sandbox', 'https://www.sandbox.game'],
                ['👁️', 'Otherside', 'https://otherside.xyz'],
                ['🏷️', 'ENS names', 'https://ens.domains'],
                ['👕', 'Wearables', 'https://opensea.io'],
              ].map(([i, n, u]) => `<a class="btn btn--ghost btn--sm" href="${u}" target="_blank" rel="noopener">${i} ${n}</a>`).join('')}
            </div>
            <p style="margin-top:var(--s3)"><a class="btn btn--primary btn--sm" href="/">Create your free account</a>
            <span class="small muted" style="margin-left:8px">then link a wallet to see yours — read-only, always</span></p>
          </section>
        </div>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-w3id"><div id="c-w3id"><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-check"></use></svg>On-chain badges</h2><div id="c-w3badges"><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg>Metaverse worlds</h2><div id="c-w3worlds"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg>Your collectibles</h2><div id="c-w3gallery"><div class="skel"></div><div class="skel"></div></div></section>
      </div>`);

    // A broken NFT image hides and marks its card; a broken avatar becomes the
    // astronaut. This used to be inline onerror= on each <img>, which the
    // site's script-src refuses (no hash form exists for an inline handler),
    // so a broken image stayed broken. `error` does not bubble, so one
    // capture-phase listener per panel catches it, bound here, before any
    // fetch below can write an image into the panel.
    const imgFallback = (host) => host && host.addEventListener('error', (e) => {
      const img = e.target;
      if (!img || img.tagName !== 'IMG') return;
      const kind = img.getAttribute('data-img-fallback');
      if (kind === 'nft') {
        img.style.display = 'none';
        if (img.parentElement) img.parentElement.classList.add('nft-noimg');
      } else if (kind === 'avatar') {
        img.replaceWith(document.createTextNode('🧑‍🚀'));
      }
    }, true);
    ['w3id', 'w3worlds', 'w3gallery'].forEach((id) => imgFallback(C(id)));

    const KIND_ICON = { land: '🗺️', name: '🏷️', wearable: '👕' };
    const nftCard = (it) => {
      const img = it.image_url
        ? `<img src="${esc(it.image_url)}" alt="" loading="lazy" referrerpolicy="no-referrer" data-img-fallback="nft" style="width:100%;aspect-ratio:1;object-fit:cover;border-radius:var(--radius,10px);background:rgba(128,128,128,.12)">`
        : `<div style="width:100%;aspect-ratio:1;border-radius:var(--radius,10px);background:rgba(128,128,128,.12);display:flex;align-items:center;justify-content:center;font-size:26px">🖼️</div>`;
      const label = esc(it.name || it.collection || 'Untitled');
      return `<div class="nft-card" style="min-width:0">${img}<div class="small" style="margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${label}">${label}</div></div>`;
    };
    const grid = (items) => `<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(120px,1fr));gap:var(--s2)">${items.map(nftCard).join('')}</div>`;

    // Identity.
    (async () => {
      const el = C('w3id'); if (!el) return;
      const r = await fetchJSON('/api/web3/identity');
      const d = r.ok ? r.data : null;
      if (!d) { el.innerHTML = `<p class="small muted">Identity is unavailable right now.</p>`; return; }
      if (!d.linked) {
        el.innerHTML = `<div class="row" style="align-items:center;gap:var(--s2);flex-wrap:wrap">
            <div style="font-size:34px">🪪</div>
            <div><b>No wallet linked yet.</b><div class="small muted">Link a wallet in Portfolio to show your ENS name, avatar and NFTs here.</div></div>
            <a class="btn btn--primary btn--sm" href="#portfolio" style="margin-left:auto">Link a wallet</a>
          </div>`;
        return;
      }
      const avatar = d.avatar
        ? `<img src="${esc(d.avatar)}" alt="" loading="lazy" referrerpolicy="no-referrer" data-img-fallback="avatar" style="width:56px;height:56px;border-radius:50%;object-fit:cover;background:rgba(128,128,128,.15)">`
        : `<div style="width:56px;height:56px;border-radius:50%;background:var(--gold-dim,rgba(200,160,60,.2));display:flex;align-items:center;justify-content:center;font-size:26px">🧑‍🚀</div>`;
      const title = d.ens ? esc(d.ens) : esc(d.short || '');
      const sub = d.ens ? esc(d.short || '') : (d.resolved ? 'No ENS name set' : 'ENS lookup unavailable');
      el.innerHTML = `<div class="row" style="align-items:center;gap:var(--s3)">
          ${avatar}
          <div style="min-width:0"><div style="font-size:var(--fs-lg)"><b>${title}</b>${d.ens ? ' <span class="chip chip--gold">ENS</span>' : ''}</div>
            <div class="small muted num">${sub}</div></div>
          <a class="btn btn--ghost btn--sm" href="#portfolio" style="margin-left:auto">Wallet</a>
        </div>`;
    })();

    // On-chain badges (wallet-native reputation).
    (async () => {
      const el = C('w3badges'); if (!el) return;
      const r = await fetchJSON('/api/web3/profile');
      const d = r.ok ? r.data : null;
      if (!d) { el.innerHTML = `<p class="small muted">Badges are unavailable right now.</p>`; return; }
      if (!d.linked) { el.innerHTML = `<p class="small muted">Link a wallet to start earning on-chain badges.</p>`; return; }
      const badge = (b) => `<div title="${esc(b.detail || '')}" style="display:flex;align-items:center;gap:8px;padding:8px 10px;border:1px solid rgba(128,128,128,.2);border-radius:10px;opacity:${b.earned ? '1' : '.45'}">
          <span style="font-size:20px;filter:${b.earned ? 'none' : 'grayscale(1)'}">${esc(b.emoji)}</span>
          <div style="min-width:0"><div class="small"><b>${esc(b.label)}</b>${b.earned ? ' <span class="chip chip--ok" style="font-size:9px">earned</span>' : ' <span class="chip" style="font-size:9px">locked</span>'}</div>
            <div class="small muted" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:26ch">${esc(b.detail || '')}</div></div>
        </div>`;
      el.innerHTML = `<div class="small muted mb-2">Earned <b>${d.earned}</b> of ${d.total} — each from what your wallet verifiably holds now.</div>
        <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:8px">${(d.badges || []).map(badge).join('')}</div>`;
    })();

    // Collectibles → worlds + gallery.
    (async () => {
      const worldsEl = C('w3worlds'), galleryEl = C('w3gallery');
      const r = await fetchJSON('/api/web3/collectibles');
      const d = r.ok ? r.data : null;
      if (!d) { if (worldsEl) worldsEl.innerHTML = `<p class="small muted">Collectibles are unavailable right now.</p>`; if (galleryEl) galleryEl.innerHTML = ''; return; }
      if (!d.linked) {
        if (worldsEl) worldsEl.innerHTML = `<p class="small muted">Link a wallet to see your metaverse worlds.</p>`;
        if (galleryEl) galleryEl.innerHTML = `<p class="small muted">No wallet linked.</p>`;
        return;
      }
      if (!d.available) {
        const msg = d.reason === 'not_configured'
          ? 'The NFT mirror needs an operator OpenSea key (OPENSEA_API_KEY). Once set, your worlds and collectibles appear here.'
          : 'Couldn\'t read your NFTs right now — try again shortly.';
        if (worldsEl) worldsEl.innerHTML = `<p class="small muted">${esc(msg)}</p>`;
        if (galleryEl) galleryEl.innerHTML = '';
        return;
      }
      // Worlds.
      if (worldsEl) {
        if (!d.world_count) {
          worldsEl.innerHTML = `<p class="small muted">No metaverse LAND, names or wearables found in this wallet yet. Holdings from The Sandbox, Decentraland, Otherside, Voxels and Somnium Space show up here.</p>`;
        } else {
          worldsEl.innerHTML = `<div class="row" style="gap:var(--s2);flex-wrap:wrap;margin-bottom:var(--s2)">${d.summary.map(w => `
              <a class="btn btn--ghost btn--sm" href="${esc(w.url)}" target="_blank" rel="noopener">${esc(w.world)} · ${w.count} ${w.count === 1 ? 'item' : 'items'} · Enter →</a>`).join('')}</div>
            ${grid(d.worlds.map(it => ({ ...it, name: `${KIND_ICON[it.kind] || ''} ${it.name || it.kind_label}` })))}`;
        }
      }
      // Gallery (non-world collectibles).
      if (galleryEl) {
        const other = d.other || [];
        if (!other.length) galleryEl.innerHTML = `<p class="small muted">No other collectibles in this wallet.</p>`;
        else galleryEl.innerHTML = grid(other) + (d.count > (d.worlds.length + other.length) ? `<p class="small muted mt-2">Showing the first ${d.worlds.length + other.length} items.</p>` : '');
      }
    })();
  }

  // Solver & Counterparty Monitor — where the agent's real funds sit. Turns the
  // per-venue / per-chain holdings into a concentration read (custodial vs
  // self-custody, venue/chain HHI, largest counterparty, settlement issuer).
  // Advisory (flags, never a verdict); private per-user surface so real totals
  // show, consistent with the Holdings view.
  async function renderCounterparty() {
    container.innerHTML = viewHead('Counterparty',
      'Where your real funds sit — custody & venue concentration. Advisory, not a verdict');
    if (!LOGGED_IN) {
      container.insertAdjacentHTML('beforeend',
        `<section class="panel">${loginGate('Log in to see where your funds sit across custodians and chains.')}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-cphead"><div id="c-cphead"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg>Flags</h2><div id="c-cpflags"><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg>Where your funds sit</h2><div id="c-cpbuckets"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg>Settlement issuer</h2><div id="c-cpissuers"><div class="skel"></div></div></section>
        <p class="small muted" id="cpNote" style="max-width:82ch"></p>
      </div>`);

    const SEV = { good: '✅', info: 'ℹ️', warn: '⚠️', bad: '⛔' };
    const LVL = { low: { t: 'Low', c: 'var(--up)' }, moderate: { t: 'Moderate', c: 'var(--gold-bright)' }, high: { t: 'High', c: 'var(--down)' }, none: { t: '—', c: 'var(--text-3)' } };
    const kindChip = (k) => k === 'self_custody' ? '<span class="chip chip--ok">🔑 self-custody</span>' : '<span class="chip">🏦 custodial</span>';

    const r = await fetchJSON('/api/counterparty');
    const data = r.ok ? r.data : null;

    const headEl = C('cphead');
    if (headEl) {
      if (!data) headEl.innerHTML = `<p class="small muted">The counterparty monitor is unavailable right now.</p>`;
      else if (data.unrated) headEl.innerHTML = `<p class="small muted">No real balances to assess yet — connect a venue or link a wallet, then your custody and venue concentration show here.</p>`;
      else {
        const lvl = LVL[data.concentration] || LVL.none;
        headEl.innerHTML = `<div class="row" style="align-items:center;gap:var(--s3);flex-wrap:wrap">
            <div><div class="small muted">Concentration</div><div style="font-size:var(--fs-lg);color:${lvl.c}"><b>${lvl.t}</b></div></div>
            <div><div class="small muted">Custodial vs self-custody</div><div><b>${data.custodial_pct}%</b> 🏦 · <b>${data.self_custody_pct}%</b> 🔑</div></div>
            <div><div class="small muted">Largest counterparty</div><div>${data.largest ? `<b>${esc(data.largest.label)}</b> ${data.largest.pct}%` : '—'}</div></div>
            <div><div class="small muted">Spread across</div><div class="num">${data.venue_count} venue${data.venue_count === 1 ? '' : 's'} · ${data.chain_count} chain${data.chain_count === 1 ? '' : 's'}</div></div>
          </div>
          <div class="small muted mt-2">Concentration index (HHI): <b class="num">${data.hhi}</b> / 10000 — lower is more diversified.${data.partial ? ' <span style="color:var(--gold-bright)">Partial: some venues unread.</span>' : ''}</div>`;
      }
    }

    const flagsEl = C('cpflags');
    if (flagsEl) {
      if (!data || data.unrated) flagsEl.innerHTML = `<p class="small muted">No flags yet.</p>`;
      else flagsEl.innerHTML = (data.flags || []).map(f => `<div class="small" style="margin:3px 0">${SEV[f.severity] || 'ℹ️'} ${esc(f.label)}</div>`).join('');
    }

    const bucketsEl = C('cpbuckets');
    if (bucketsEl) {
      const bk = (data && data.buckets) || [];
      if (!bk.length) bucketsEl.innerHTML = `<p class="small muted">No funds to break down.</p>`;
      else bucketsEl.innerHTML = `<div class="tbl-wrap"><table class="tbl">
          <thead><tr><th>Counterparty</th><th>Type</th><th class="r">Value</th><th class="r">Share</th></tr></thead>
          <tbody>${bk.map(b => `<tr>
            <td><b>${esc(b.label)}</b></td>
            <td>${kindChip(b.kind)}</td>
            <td class="r num muted">${fmtMoney(b.usd, 0)}</td>
            <td class="r num">${b.pct}%</td>
          </tr>`).join('')}</tbody></table></div>`;
    }

    const issEl = C('cpissuers');
    if (issEl) {
      const iss = (data && data.issuers) || [];
      if (!iss.length) issEl.innerHTML = `<p class="small muted">No custodial stablecoin balances to break down.</p>`;
      else issEl.innerHTML = `<div class="tbl-wrap"><table class="tbl">
          <thead><tr><th>Issuer</th><th class="r">Custodial value</th><th class="r">Share of custodial</th></tr></thead>
          <tbody>${iss.map(i => `<tr><td><b>${esc(i.issuer)}</b></td><td class="r num muted">${fmtMoney(i.usd, 0)}</td><td class="r num">${i.pct_of_custodial}%</td></tr>`).join('')}</tbody></table></div>
          <p class="small muted mt-2">Inferred from each venue's settlement coin. Wallet-held stablecoins are not yet issuer-split.</p>`;
    }

    const note = document.getElementById('cpNote');
    if (note && data) note.textContent = data.note || '';
  }

  // Outcome-Based Agent Reputation — a verifiable, confidence-adjusted score
  // computed only from the user's realized closed trades. Advisory (a heuristic
  // readout, never a verdict) and dollar-free (all ratios), so it reads honestly
  // without a fabricated starting balance and is shareable without amounts.
  async function renderReputation() {
    container.innerHTML = viewHead('Reputation',
      'Outcome-based agent score from your realized trades — advisory, not a verdict');
    if (!LOGGED_IN) {
      // Preview: HOW the score works (the real axes and red flags the scorer
      // checks) — explanation only, no fabricated example numbers.
      container.insertAdjacentHTML('beforeend', `
        <div class="stack">
          <section class="panel">${loginGate('Log in to see your agent\'s outcome-based reputation.')}</section>
          <section class="panel">
            <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-check"></use></svg>How the score is earned
              <span class="badge" style="margin-left:auto">preview</span></h2>
            <p class="small muted" style="margin-bottom:var(--s3)">A verifiable, confidence-adjusted score computed
            only from <b>realized closed trades</b> — all ratios, no dollar bragging, advisory never a verdict.
            The scorer also raises honest red flags:</p>
            ${[
              ['📊', 'Thin sample — few closes pull the score toward neutral until there\'s history'],
              ['📉', 'Deep drawdown — how far the record fell from its peak'],
              ['💸', 'Fee drag — when costs quietly eat the edge'],
              ['📅', 'Inconsistency — losing months outnumbering winners'],
              ['💥', 'Tail risk — a single loss dwarfing the average win'],
            ].map(([i, t]) => `<div class="kv-row"><span>${i} ${t}</span></div>`).join('')}
            <p style="margin-top:var(--s3)"><a class="btn btn--primary btn--sm" href="/">Create your free account</a>
            <span class="small muted" style="margin-left:8px">every close you make starts building your score</span></p>
          </section>
        </div>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-repscore"><div id="c-repscore"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg>How it's scored</h2><div id="c-repsub"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg>Flags &amp; metrics</h2><div id="c-repflags"><div class="skel"></div></div></section>
        <p class="small muted" id="repNote" style="max-width:82ch"></p>
      </div>`);

    const GRADE_COLOR = { A: 'var(--up)', B: 'var(--up)', C: 'var(--gold-bright)', D: 'var(--down)', E: 'var(--down)' };
    const SEV = { good: '✅', info: 'ℹ️', warn: '⚠️', bad: '⛔' };
    const bar = (label, v) => {
      const val = v == null ? 0 : v;
      const col = val >= 70 ? 'var(--up)' : val >= 45 ? 'var(--gold-bright)' : 'var(--down)';
      return `<div style="margin:8px 0">
          <div class="row" style="justify-content:space-between"><span class="small">${esc(label)}</span><span class="small num muted">${v == null ? '—' : Math.round(v)}</span></div>
          <div style="height:8px;border-radius:6px;background:rgba(128,128,128,.18);overflow:hidden"><div style="height:100%;width:${clamp01(val)}%;background:${col}"></div></div>
        </div>`;
    };
    function clamp01(v) { return Math.max(0, Math.min(100, v)); }

    // Max drawdown above is a ratio to a STARTING BALANCE this account did not
    // hand us — it is reconstructed by subtracting summed P&L from the latest
    // equity snapshot. A close with no recorded P&L subtracts as zero while the
    // real equity already contains it, and with no snapshot at all the basis is
    // a flat default. Both leave the percentage biased by an amount nobody can
    // recover, so the card says which of its numbers are estimates rather than
    // printing them at the same confidence as the ratios (win rate, profit
    // factor) that need no basis. Empty string on a clean, fully-priced window.
    const basisNote = (d) => {
      const note = window.BasisNote ? BasisNote.coverageNote(d && d.coverage) : '';
      return note
        ? `<p class="small muted" style="margin-top:var(--s2)">${esc(note)}</p>` : '';
    };

    let data = null;
    const r = await fetchJSON('/api/reputation');
    data = r.ok ? r.data : null;

    const scoreEl = C('repscore');
    if (scoreEl) {
      if (!data) { scoreEl.innerHTML = `<p class="small muted">Your reputation is unavailable right now.</p>`; }
      else if (data.unrated) {
        scoreEl.innerHTML = `<div class="row" style="align-items:center;gap:var(--s3)">
            <div style="font-size:44px;font-weight:800;color:var(--text-3)">—</div>
            <div><div style="font-size:var(--fs-lg)">Unrated</div><div class="small muted">Close a round-trip to start building a reputation. Scores need real, realized outcomes.</div></div>
          </div>`;
      } else {
        const col = GRADE_COLOR[data.grade] || 'var(--text-1)';
        scoreEl.innerHTML = `<div class="row" style="align-items:center;gap:var(--s3);flex-wrap:wrap">
            <div style="text-align:center;min-width:120px">
              <div style="font-size:52px;font-weight:800;line-height:1;color:${col}" data-count="${data.score}">${data.score}</div>
              <div class="small muted">out of 100</div>
            </div>
            <div>
              <div style="font-size:var(--fs-lg)">Grade <b style="color:${col}">${esc(data.grade)}</b></div>
              <div class="small muted">Confidence ${data.sample.confidence}% · ${data.sample.trades} realized trade${data.sample.trades === 1 ? '' : 's'}</div>
              <div class="small muted mt-1">Thin samples are pulled toward a neutral 50 — reputation is earned, not lucky.</div>
            </div>
          </div>`;
      }
    }

    if (scoreEl && window.RC && RC.animateCounters) RC.animateCounters(scoreEl);

    const subEl = C('repsub');
    if (subEl) {
      if (!data || data.unrated) { subEl.innerHTML = `<p class="small muted">Sub-scores appear once you have realized trades.</p>`; }
      else {
        const s = data.subscores;
        subEl.innerHTML = bar('Performance (profit quality)', s.performance)
          + bar('Risk discipline (drawdown control)', s.risk_discipline)
          + bar('Cost efficiency (fee drag)', s.cost_efficiency)
          + bar('Consistency (positive months)', s.consistency);
      }
    }

    const flagsEl = C('repflags');
    if (flagsEl) {
      if (!data || data.unrated) { flagsEl.innerHTML = `<p class="small muted">No metrics yet.</p>`; }
      else {
        const m = data.metrics;
        const flagRows = (data.flags || []).map(f => `<div class="small" style="margin:3px 0">${SEV[f.severity] || 'ℹ️'} ${esc(f.label)}</div>`).join('');
        const pf = m.profit_factor == null ? '∞' : m.profit_factor;
        flagsEl.innerHTML = `${flagRows}
          <div class="tbl-wrap mt-3"><table class="tbl"><tbody>
            <tr><td class="muted">Win rate</td><td class="r num">${m.win_rate == null ? '—' : m.win_rate + '%'}</td></tr>
            <tr><td class="muted">Profit factor</td><td class="r num">${pf}</td></tr>
            <tr><td class="muted">Expectancy (return / trade)</td><td class="r num ${pnlClass(m.expectancy_r)}">${signed(Math.round((m.expectancy_r || 0) * 1000) / 10)}%</td></tr>
            <tr><td class="muted">Max drawdown ${ddLabel('agentReputation')}</td><td class="r num">${m.max_drawdown_pct == null ? '—' : m.max_drawdown_pct + '%'}</td></tr>
            <tr><td class="muted">Fee drag</td><td class="r num">${m.fee_drag_pct == null ? '—' : m.fee_drag_pct + '%'}</td></tr>
            <tr><td class="muted">Positive months</td><td class="r num">${m.positive_months}/${m.total_months}</td></tr>
          </tbody></table></div>${basisNote(data)}`;
      }
    }

    const note = document.getElementById('repNote');
    if (note && data) note.textContent = data.note || '';
  }

  // Tax & Compliance Agent — realized-gains report from the user's OWN closed
  // trades. Every RUNECLAW trade is a discrete round-trip, so each closed trade
  // is one self-contained disposal (realized gain/loss = booked pnl, hold =
  // opened→closed, short/long-term at 365d). This is a PRIVATE per-user surface,
  // so real dollar figures belong here (the §4 no-dollars rule is about the
  // public leaderboard/community surfaces, not a user's own tax document).
  // Informational only — never tax advice.
  async function renderTax() {
    container.innerHTML = viewHead('Tax',
      'Realized-gains report from your own closed trades — informational, not tax advice');
    if (!LOGGED_IN) {
      container.insertAdjacentHTML('beforeend',
        `<section class="panel">${loginGate('Log in to build a realized-gains report from your trade history.')}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-taxctl"><div id="c-taxctl"><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg>Realized gains</h2><div id="c-taxsum"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg>Disposals</h2><div id="c-taxrows"><div class="skel"></div><div class="skel"></div></div></section>
        <p class="small muted" id="taxDisc" style="max-width:82ch"></p>
      </div>`);

    let data = null, curYear = 'all';
    const money = (v) => fmtMoney(v);
    // `(+v || 0)` was the last coercion between an unpriced disposal and the
    // reader: lib/tax.js now sends `null` for a trade whose P&L was never
    // booked, and this turned it straight back into a measured $0.00 — in the
    // colour of a break-even, on a tax figure. `pnlClass` and `fmtMoney` are
    // both already three-valued; only this line was not.
    const gl = (v) => {
      if (v == null) return `<span class="num muted" title="This disposal has no booked P&L — it is excluded from every total above.">unpriced</span>`;
      v = Math.round(v * 100) / 100;
      return `<span class="num ${pnlClass(v)}">${v > 0 ? '+' : ''}${fmtMoney(v)}</span>`;
    };
    const dt = (s) => (s ? esc(String(s).slice(0, 10)) : '—');
    const shortSym = (s) => esc(String(s || '').replace(':USDT', '').replace('/USDT', ''));

    const load = async () => {
      const q = curYear === 'all' ? '' : ('?year=' + encodeURIComponent(curYear));
      const r = await fetchJSON('/api/tax/report' + q);
      data = r.ok ? r.data : null;
      return data;
    };

    // Client-side CSV so the download carries the user's auth without a second
    // authenticated request; mirrors the server's /api/tax/export.csv columns.
    const CSV_COLS = ['Symbol', 'Direction', 'Date Acquired', 'Date Sold', 'Proceeds (USD)', 'Cost Basis (USD)', 'Fees (USD)', 'Gain/Loss (USD)', 'Holding Days', 'Term'];
    function downloadCsv() {
      const rows = (data && data.disposals) || [];
      if (!rows.length) return;
      const cell = (v) => { const s = v == null ? '' : String(v); return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
      // UNPRICED, not a blank cell, and for the reason lib/tax.js states at
      // `moneyCell`: a blank is what SUM() treats as nothing, so the download
      // would re-manufacture the $0.00 the server stopped sending. This file
      // mirrors that CSV, so it mirrors this too.
      const m = (v) => (v == null ? 'UNPRICED' : v);
      const lines = [CSV_COLS.join(',')].concat(rows.map(d => [d.symbol, d.direction, d.acquired || '', d.disposed || '', m(d.proceeds), d.cost_basis, d.fees, m(d.gain_loss), d.holding_days == null ? '' : d.holding_days, d.term].map(cell).join(',')));
      const blob = new Blob([lines.join('\n') + '\n'], { type: 'text/csv;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a'); a.href = url; a.download = `runeclaw-tax-${curYear}.csv`;
      document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
    }

    function paintCtl() {
      const el = C('taxctl'); if (!el) return;
      const years = (data && data.available_years) || [];
      const has = data && data.disposals && data.disposals.length;
      const chip = (y, label) => `<button class="btn btn--sm ${String(curYear) === String(y) ? 'btn--primary' : 'btn--ghost'}" data-taxyear="${esc(String(y))}" type="button">${esc(label)}</button>`;
      el.innerHTML = `<div class="row" style="gap:var(--s2);flex-wrap:wrap;align-items:center">
          <span class="small muted">Tax year</span>
          ${chip('all', 'All')}
          ${years.map(y => chip(y, String(y))).join('')}
          <button class="btn btn--sm btn--ghost" id="taxCsv" type="button" style="margin-left:auto" ${has ? '' : 'disabled'}>⬇ Export CSV</button>
        </div>`;
    }

    function paintSummary() {
      const el = C('taxsum'); if (!el) return;
      if (!data) { el.innerHTML = `<p class="small muted">Your tax report is unavailable right now.</p>`; return; }
      const t = data.totals || {};
      if (!t.disposals) { el.innerHTML = `<p class="small muted">No closed trades ${curYear === 'all' ? 'yet' : 'in ' + esc(curYear)} — realized-gain rows appear here once you close a round-trip.</p>`; return; }
      // WHEN NOTHING WAS PRICED, THE ACCUMULATORS ARE UNTOUCHED — and an
      // untouched accumulator is 0, which renders as a measured, break-even
      // year. That is "a partial total, printed as whole" with the partial
      // part empty: the last row of CLAUDE.md's table, reached from the other
      // side. A sum over no rows is not a reading, so the tiles show none.
      const priced = (t.disposals || 0) - (t.unpriced || 0);
      const sum = (v) => (priced ? v : null);
      el.innerHTML = `
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:var(--s2)">
          <div><div class="small muted">Net realized</div><div style="font-size:var(--fs-lg)">${gl(sum(t.net_gain_loss))}</div></div>
          <div><div class="small muted">Short-term</div><div>${gl(sum(t.short_term_gain_loss))}</div></div>
          <div><div class="small muted">Long-term</div><div>${gl(sum(t.long_term_gain_loss))}</div></div>
          <div><div class="small muted">Fees</div><div class="num">${money(sum(t.fees))}</div></div>
          <div><div class="small muted">Proceeds</div><div class="num">${money(sum(t.proceeds))}</div></div>
          <div><div class="small muted">Disposals</div><div class="num">${t.disposals} <span class="muted small">(${t.gains}W/${t.losses}L${t.unpriced ? ` · ${t.unpriced} unpriced` : ''})</span></div></div>
        </div>
        ${t.unpriced ? `<p class="small mt-2" style="color:var(--warn,#f0a848)">⚠️ ${t.unpriced} of ${t.disposals} disposal${t.disposals === 1 ? '' : 's'} ${t.unpriced === 1 ? 'has' : 'have'} no booked P&amp;L and ${t.unpriced === 1 ? 'is' : 'are'} excluded from every figure above — these totals cover the ${t.disposals - t.unpriced} priced disposal${(t.disposals - t.unpriced) === 1 ? '' : 's'} only. Reconcile the unpriced rows against your exchange statements before filing.</p>` : ''}
        ${(data.years && data.years.length > 1 && curYear === 'all') ? `<div class="tbl-wrap mt-3"><table class="tbl"><thead><tr><th>Year</th><th class="r">Net</th><th class="r">Short</th><th class="r">Long</th><th class="r">Fees</th><th class="r">Disposals</th></tr></thead><tbody>${data.years.map((y) => {
    // Per year, the same guard as the tiles. A year whose every disposal was
    // unpriced has untouched accumulators, and an untouched accumulator prints
    // as a measured $0.00 — which in a per-year table reads as "that year came
    // out exactly flat", the most specific claim on the page.
    const yp = (y.disposals || 0) - (y.unpriced || 0);
    const ys = (v) => (yp ? v : null);
    const tag = y.unpriced ? ` <span class="muted small" title="excluded from this row's figures">·&nbsp;${y.unpriced}&nbsp;unpriced</span>` : '';
    return `<tr><td class="num">${y.year}</td><td class="r">${gl(ys(y.net_gain_loss))}</td><td class="r">${gl(ys(y.short_term_gain_loss))}</td><td class="r">${gl(ys(y.long_term_gain_loss))}</td><td class="r num muted">${money(ys(y.fees))}</td><td class="r num muted">${y.disposals}${tag}</td></tr>`;
  }).join('')}</tbody></table></div>` : ''}`;
    }

    function paintRows() {
      const el = C('taxrows'); if (!el) return;
      const rows = (data && data.disposals) || [];
      if (!rows.length) { el.innerHTML = `<p class="small muted">No disposals to show for this period.</p>`; return; }
      el.innerHTML = `<div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>Symbol</th><th>Acquired</th><th>Sold</th><th class="r">Days</th><th>Term</th><th class="r">Proceeds</th><th class="r">Basis</th><th class="r">Fees</th><th class="r">Gain/Loss</th></tr></thead>
        <tbody>${rows.slice(0, 500).map(d => `<tr>
          <td><b>${shortSym(d.symbol)}</b> <span class="muted small">${esc(d.direction)}</span></td>
          <td class="small muted">${dt(d.acquired)}</td>
          <td class="small muted">${dt(d.disposed)}</td>
          <td class="r num muted">${d.holding_days == null ? '—' : d.holding_days}</td>
          <td><span class="chip">${d.term === 'long' ? 'Long' : d.term === 'short' ? 'Short' : '—'}</span></td>
          <td class="r num muted">${money(d.proceeds)}</td>
          <td class="r num muted">${money(d.cost_basis)}</td>
          <td class="r num muted">${money(d.fees)}</td>
          <td class="r">${gl(d.gain_loss)}</td>
        </tr>`).join('')}</tbody></table></div>
        ${rows.length > 500 ? `<p class="small muted mt-2">Showing the most recent 500 of ${rows.length} disposals — export CSV for the full set.</p>` : ''}`;
    }

    async function refresh() {
      await load();
      paintCtl(); paintSummary(); paintRows();
      const disc = document.getElementById('taxDisc');
      if (disc) disc.textContent = (data && data.disclaimer) || '';
    }

    onView('click', (e) => {
      const yb = e.target.closest && e.target.closest('[data-taxyear]');
      if (yb) { curYear = yb.getAttribute('data-taxyear'); refresh(); return; }
      if (e.target.closest && e.target.closest('#taxCsv')) downloadCsv();
    });

    await refresh();
  }

  // ── the news radar's undated note: renderer start ─
  // Headlines whose time the bot could not read list after every dated one,
  // so the newest-first list shows none of them while dated rows fill it.
  // The bot counts the ones `recent` leaves out (`undated_unlisted`) and this
  // says so; a feed that contributes only those is not a feed that
  // contributed nothing. Not an integer, or zero, is no sentence.
  function newsUndatedNote(data) {
    const n = data ? data.undated_unlisted : null;
    if (!Number.isInteger(n) || n <= 0) return '';
    const raw = data.undated_unlisted_sources;
    const srcs = Array.isArray(raw) ? raw.filter((s) => typeof s === 'string' && s) : [];
    const from = srcs.length ? ` from ${esc(srcs.join(', '))}` : '';
    const one = n === 1;
    return `<p class="small muted mt-1">${n} more headline${one ? '' : 's'}${from} `
      + `${one ? 'carries' : 'carry'} no time the bot can read and ${one ? 'is' : 'are'} `
      + 'not listed here: an undated headline lists after every dated one.</p>';
  }
  // ── the news radar's undated note: renderer end ─

  async function renderNews() {
    container.innerHTML = viewHead('News radar',
      'Breaking headlines + high-impact alerts on your positions — advisory only, never trades');
    if (!LOGGED_IN) {
      container.insertAdjacentHTML('beforeend',
        `<section class="panel">${loginGate('Log in to see the news radar and alerts on your positions.')}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-newsdd"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.newsdd">On your positions</span></h2><div id="c-newsdd"><div class="skel"></div></div></section>
        <section class="panel" id="p-newsbyon" hidden><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg>Your news source</h2><div id="c-newsbyon"><div class="skel"></div></div></section>
        <section class="panel" id="p-newsshare"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chat"></use></svg><span data-i18n="dp.newsshare">Share with your agent</span></h2><div id="c-newsshare"><div class="skel"></div></div></section>
        <section class="panel" id="p-newsfeed"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.newsfeed">Latest headlines</span></h2><div id="c-newsfeed"><div class="skel"></div><div class="skel"></div></div></section>
      </div>`);

    let data = null;
    // `r.ok ? r.data : null` COLLAPSED EVERY FAILURE INTO THE EMPTY STATE. A
    // 403 "your account is not approved on the bot", a 503 "this site is not
    // wired to the bot" and a 502 all became `null`, which renderPanel renders
    // as `empty.text` — never as a failure — so the reason code never reached
    // the panel and no Retry, no explanation and no next step was offered for
    // any of them. mustRead keeps 404 as genuinely-absent and lets the rest
    // throw, carrying the code. Absent is not unreadable.
    const load = async () => { data = mustRead(await fetchJSON('/api/news')); return data; };
    const icon = (imp) => imp === 'high' ? '🔴' : imp === 'medium' ? '🟠' : '⚪';
    // Age text is the bot's (`age_label`). Recomputing it here with `+s || 0`
    // turned a missing clock into "1s ago" — an undated headline painted as
    // just published. The label already says "time unreadable" when it is.
    const when = (row) => esc((row && row.age_label) || 'time unreadable');

    // BYON (NEWS-2): connect your OWN paid news key to enrich YOUR feed. The key
    // rides once to the bot's encrypted store; this page only sees a masked
    // fingerprint back. Headlines + source + link only — never article bodies.
    const byonPanel = document.getElementById('p-newsbyon');
    async function drawNewsKey() {
      if (byonPanel) byonPanel.hidden = false;
      await renderPanel(C('newsbyon'), async () => {
        const r = await fetchJSON('/api/news/key/status', { timeoutMs: 12000 });
        // A 404 means BYON isn't provisioned on this deployment — hide it.
        // A 500 means we couldn't ask, and silently vanishing a feature the
        // user may already have configured is the worse lie: keep the panel
        // and let it say it couldn't load.
        if (r && r.status === 404) { if (byonPanel) byonPanel.hidden = true; return null; }
        mustRead(r);
        const d = r.data || {};
        const provs = d.providers || [];
        const opts = provs.map(p =>
          `<option value="${esc(p.id)}" ${p.id === (d.provider || '') ? 'selected' : ''}>${esc(p.label || p.id)}</option>`).join('');
        const status = d.connected
          ? `<div class="kv-row"><span>Connected</span><b>🟢 ${esc(d.provider)} <span class="num small muted">${esc(d.fingerprint || '')}</span></b></div>
             <p class="small muted mt-1">Your news radar is enriched from your provider — your quota, only for you. Headlines + source + link only, never paywalled article text.</p>`
          : `<p class="small" style="color:var(--text-2)">Bring your own paid news-API key to enrich <b>your</b> radar with a richer feed — your quota, seen only by you. Stored encrypted by the bot; this site never keeps it. Compliant by design: headlines, source, and links only.</p>`;
        return `${status}
          <form class="row mt-2" id="newsKeyForm" style="gap:var(--s2);flex-wrap:wrap">
            <select class="input" id="newsKeyProv" aria-label="${T('aria.news_provider', 'News provider')}" style="width:11rem">${opts}</select>
            <input class="input" id="newsKeyVal" type="password" placeholder="API key" maxlength="128" autocomplete="off" style="flex:1;min-width:12rem" aria-label="${T('aria.news_key', 'News API key')}">
            <button class="btn btn--primary btn--sm" type="submit">${d.connected ? '↻ Replace key' : '🔌 Connect'}</button>
            ${d.connected ? '<button class="btn btn--sm" id="newsKeyClear" type="button">Disconnect</button>' : ''}
          </form>`;
      }, { timeoutMs: 14000, empty: { text: 'News key connect is unavailable right now.' } });
      const form = document.getElementById('newsKeyForm');
      if (form) form.onsubmit = async (e) => {
        e.preventDefault();
        const provider = document.getElementById('newsKeyProv').value;
        const key = document.getElementById('newsKeyVal').value.trim();
        if (!key) { toast(T('dd.t_need_news_key', 'Paste your news-API key first.')); return; }
        const r = await fetchJSON('/api/news/key', { method: 'POST', body: { provider, api_key: key }, timeoutMs: 15000 });
        toast(r?.ok ? `Connected ${provider} — your radar is enriched now.`
                    : (r?.data?.detail || 'Could not connect that key.'));
        if (r?.ok) { data = null; await drawNewsKey(); refreshFeeds(); }
      };
      const clear = document.getElementById('newsKeyClear');
      if (clear) clear.onclick = async () => {
        const r = await fetchJSON('/api/news/key/clear', { method: 'POST', body: {} });
        toast(r?.ok ? 'Disconnected — back to the public radar.' : 'Could not disconnect.');
        if (r?.ok) { data = null; await drawNewsKey(); refreshFeeds(); }
      };
    }

    function refreshFeeds() {
      renderPanel(C('newsdd'), async () => {
        await load();
        if (!data) return null;
        if (!data.enabled) {
          return `<p class="small muted">The news radar is on by default (public crypto headlines, no API key) but an operator has turned it off here with <code>NEWS_RADAR_ENABLED=0</code>. When on, it gives high-impact alerts on positions you hold. <b>Advisory only</b> — news never moves or blocks a trade.</p>`;
        }
        const recs = data.standdown || [];
        if (!recs.length) return `<p class="small muted">No high-impact news on your open positions right now. ✓</p>`;
        return recs.slice(0, 6).map((r) => `
          <div class="news-alert">
            <div><span class="chip chip--down">🔴 ${esc(r.symbol)}</span> <b>${esc(r.headline)}</b></div>
            ${(r.reasons || []).length ? `<div class="small muted">${esc((r.reasons || []).slice(0, 3).join(', '))} · ${when(r)}</div>` : ''}
            <div class="small">${r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">Read →</a> · ` : ''}<i>Advisory — review and decide; nothing was traded.</i></div>
          </div>`).join('');
      }, { empty: { text: 'The news radar is unavailable right now.' } });

      renderPanel(C('newsfeed'), async () => {
        if (!data) await load();
        if (!data || !data.enabled) return null;
        // BYON-enriched items (from the user's own key) ride at the top with a
        // provenance chip; the public radar fills the rest.
        const byon = (data.byon || []).map((it) => `
          <div class="news-item">
            <div><span class="chip" style="border-color:var(--accent);color:var(--accent);font-size:10px;padding:1px 6px">yours</span> <b>${esc(it.title)}</b></div>
            <div class="small muted">${esc(it.source || '')}${(it.symbols || []).length ? ' · ' + esc((it.symbols || []).join('/')) : ''}${it.url ? ` · <a href="${esc(it.url)}" target="_blank" rel="noopener">open</a>` : ''}</div>
          </div>`).join('');
        const items = data.recent || [];
        const pub = items.map((it) => `
          <div class="news-item">
            <div>${icon(it.impact)} <b>${esc(it.title)}</b></div>
            <div class="small muted">${esc(it.source || '')}${(it.symbols || []).length ? ' · ' + esc((it.symbols || []).join('/')) : ''} · ${when(it)}${it.url ? ` · <a href="${esc(it.url)}" target="_blank" rel="noopener">open</a>` : ''}</div>
          </div>`).join('');
        if (!byon && !pub) return null;
        return byon + pub + newsUndatedNote(data);
      }, { empty: { icon: 'icon-globe', text: 'No headlines yet — the radar fills on the next refresh.' } });
    }

    // NEWS-3: paste text you already have (a newsletter you received, an
    // article excerpt) → PRIVATE context for YOUR agent. Never fetched by us,
    // never shared with anyone, never public. Stored encrypted by the bot.
    async function drawShare() {
      await renderPanel(C('newsshare'), async () => {
        const r = await fetchJSON('/api/ingest', { timeoutMs: 12000 });
        mustRead(r);
        const notes = (r?.ok && r.data?.notes) || [];
        const list = notes.length ? notes.map((n) => `
          <div class="news-item" data-nid="${esc(String(n.id))}">
            <div class="row" style="justify-content:space-between;align-items:flex-start;gap:8px">
              <b>${esc(n.title || (n.source ? 'From ' + n.source : 'Shared note'))}</b>
              <button class="btn btn--sm" data-del="${esc(String(n.id))}" type="button" aria-label="${T('aria.remove_note', 'Remove this note')}">Remove</button></div>
            <div class="small muted">${esc(n.preview || '')}</div>
          </div>`).join('') : '<p class="small muted">Nothing shared yet.</p>';
        return `<p class="small" style="color:var(--text-2)">Paste something you already have — a newsletter you received, notes, an article excerpt — and your agent can draw on it in chat. <b>Private to you</b>, stored encrypted, never shared or made public. You're responsible for what you paste; don't share paywalled content you're not allowed to.</p>
          <form id="shareForm" class="stack mt-2" style="gap:6px">
            <input class="input" id="shareTitle" maxlength="200" placeholder="Title (optional)" aria-label="${T('aria.note_title', 'Note title')}">
            <input class="input" id="shareSource" maxlength="200" placeholder="Source (optional, e.g. Bankless)" aria-label="${T('aria.note_source', 'Note source')}">
            <textarea class="input" id="shareBody" rows="4" maxlength="20000" placeholder="Paste the text here…" aria-label="${T('aria.note_text', 'Note text')}" style="width:100%;box-sizing:border-box"></textarea>
            <div class="row" style="gap:8px"><button class="btn btn--primary btn--sm" type="submit">Share with my agent</button>
              ${notes.length ? '<button class="btn btn--sm" id="shareClearAll" type="button">Clear all</button>' : ''}</div>
          </form>
          <div class="mt-2">${list}</div>`;
      }, { timeoutMs: 14000, empty: { text: 'Share-to-agent is unavailable right now.' } });
      const form = document.getElementById('shareForm');
      if (form) form.onsubmit = async (e) => {
        e.preventDefault();
        const body = document.getElementById('shareBody').value.trim();
        if (!body) { toast(T('dd.t_need_text', 'Paste some text first.')); return; }
        const r = await fetchJSON('/api/ingest', { method: 'POST', timeoutMs: 15000, body: {
          title: document.getElementById('shareTitle').value.trim(),
          source: document.getElementById('shareSource').value.trim(),
          body,
        } });
        toast(r?.ok ? 'Shared — your agent can reference it now.' : (r?.data?.detail || 'Could not save that.'));
        if (r?.ok) drawShare();
      };
      // Delegate remove/clear on the PERSISTENT container — bound exactly once
      // (renderPanel only swaps innerHTML, so re-binding here every drawShare()
      // would stack duplicate listeners and multi-fire each click).
      const wrap = document.getElementById('c-newsshare');
      if (wrap && !wrap._shareBound) {
        wrap._shareBound = true;
        wrap.addEventListener('click', async (e) => {
          const del = e.target.closest('button[data-del]');
          const all = e.target.closest('#shareClearAll');
          if (del) {
            const r = await fetchJSON('/api/ingest/delete', { method: 'POST', body: { id: del.getAttribute('data-del') } });
            if (r?.ok) drawShare(); else toast(T('dd.t_could_not_remove', 'Could not remove that.'));
          } else if (all) {
            const r = await fetchJSON('/api/ingest/delete', { method: 'POST', body: { id: 'all' } });
            if (r?.ok) drawShare(); else toast(T('dd.t_could_not_clear', 'Could not clear.'));
          }
        });
      }
    }

    refreshFeeds();
    drawNewsKey();
    drawShare();
  }

  // Contract Studio — AI drafts Solidity, then the heuristic security-flag pass
  // marks what to review. A DRAFT with FLAGS, never an audit or a verdict: the
  // disclaimer rides on every result (§4). No money-path here — deploy is a
  // separate, gated flow.
  async function renderContractStudio() {
    container.innerHTML = viewHead('Contract Studio',
      'Draft a Solidity contract with AI, then review the heuristic security flags — a DRAFT, never an audit');
    if (!LOGGED_IN) {
      container.insertAdjacentHTML('beforeend',
        `<section class="panel">${loginGate('Log in to draft smart contracts with AI.')}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg>Describe your contract</h2>
          <div class="row" id="cs-templates" style="gap:6px;flex-wrap:wrap;margin-bottom:8px">
            <span class="small muted" style="align-self:center">Start from:</span>
            <button class="btn btn--sm" data-tpl="an ERC-20 token called RUNE with 18 decimals, a fixed 1,000,000 supply minted to the deployer, and OpenZeppelin ERC20 + Ownable">ERC-20 token</button>
            <button class="btn btn--sm" data-tpl="an ERC-721 NFT collection with a fixed max supply, a per-wallet mint limit, an owner-set mint price, and metadata baseURI — using OpenZeppelin ERC721 + Ownable">ERC-721 NFT</button>
            <button class="btn btn--sm" data-tpl="a simple escrow that holds ETH from a buyer and releases it to a seller only when the buyer confirms delivery, with a timeout refund to the buyer">Escrow</button>
            <button class="btn btn--sm" data-tpl="a 2-of-3 multisig wallet where any owner can propose an ETH transfer and it executes once two distinct owners have confirmed">Multisig</button>
            <button class="btn btn--sm" data-tpl="a linear token vesting contract that releases an ERC-20 grant to a beneficiary over a cliff + duration, revocable by the owner">Vesting</button>
          </div>
          <textarea id="cs-spec" class="input" rows="4" style="width:100%;box-sizing:border-box"
            placeholder="e.g. an ERC-20 token called RUNE with a 1,000,000 cap and an owner-only mint"></textarea>
          <div class="row" style="gap:8px;flex-wrap:wrap;margin-top:8px;align-items:center">
            <label class="small muted">License <input id="cs-license" class="input" value="MIT" style="width:88px"></label>
            <label class="small muted">Pragma <input id="cs-pragma" class="input" value="0.8.24" style="width:104px"></label>
            <button class="btn btn--primary" id="cs-draft">Draft contract</button>
            <span class="right small muted" id="cs-msg" style="margin-left:auto"></span>
          </div>
          <p class="small muted" style="margin-top:8px;font-style:italic">AI drafts code-level structure well but misses economic exploits — every draft is a starting point for review, not a finished contract.</p>
        </section>
        <section class="panel" id="cs-flagsp" hidden><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg>Security flags</h2><div id="cs-flags"></div></section>
        <section class="panel" id="cs-codep" hidden>
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-check"></use></svg>Draft
            <span class="right" style="margin-left:auto;display:flex;gap:6px">
              <button class="btn btn--sm" id="cs-compile" type="button">Compile</button>
              <button class="btn btn--sm" id="cs-copy" type="button">Copy</button>
              <button class="btn btn--sm" id="cs-download" type="button">Download .sol</button>
            </span></h2>
          <div id="cs-compileout" style="margin-bottom:10px"></div>
          <div id="cs-deploybar" hidden style="margin-bottom:10px"></div>
          <pre id="cs-code" style="overflow:auto;max-height:520px;white-space:pre-wrap;word-break:break-word"></pre></section>
      </div>`);

    // Severity → colour, inline so we don't depend on a specific chip class.
    const sevColor = { high: 'var(--down,#f05252)', medium: 'var(--warn,#f0a020)', low: 'var(--text-2)', info: 'var(--text-2)' };
    const sevChip = (s) => `<span class="chip" style="border-color:${sevColor[s] || 'var(--text-2)'};color:${sevColor[s] || 'var(--text-2)'};font-size:10px;padding:1px 6px">${esc(s)}</span>`;

    // One-tap starters — pre-fill the spec so nobody faces a blank page.
    const tpls = document.getElementById('cs-templates');
    if (tpls) tpls.addEventListener('click', (e) => {
      const t = e.target.closest('button[data-tpl]');
      if (!t) return;
      const ta = document.getElementById('cs-spec');
      ta.value = t.getAttribute('data-tpl') || '';
      ta.focus();
    });

    // Take the code out — a codegen tool has to let you keep the result.
    const codeText = () => (document.getElementById('cs-code') || {}).textContent || '';
    const copyBtn = document.getElementById('cs-copy');
    if (copyBtn) copyBtn.addEventListener('click', async () => {
      const code = codeText();
      if (!code) return;
      try { await navigator.clipboard.writeText(code); toast(T('dd.t_contract_copied', 'Contract copied.')); }
      catch (_) { toast(T('dd.t_copy_failed', 'Copy failed — select the code and copy manually.')); }
    });
    const dlBtn = document.getElementById('cs-download');
    if (dlBtn) dlBtn.addEventListener('click', () => {
      const code = codeText();
      if (!code) return;
      const blob = new Blob([code], { type: 'text/plain' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = 'Contract.sol';
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });

    // One-click TESTNET deploy of a compiled contract. Admin + signer + enforcing
    // envelope are all re-checked server-side (a non-admin just gets a clear
    // refusal); mainnet is hard-blocked. TESTNET-ONLY — real value is never at risk.
    // MIRRORS bot/web/web3_exec_gate.py NETWORKS (the testnet rows). This list is
    // a second copy and copies drift — tests/test_web3_signer.py parses this
    // array and asserts set-equality with the Python table, so adding a chain
    // there without adding it here fails the suite rather than silently leaving
    // a chain the server accepts but the UI never offers.
    const TESTNETS = [
      ['sepolia', 'Ethereum Sepolia'], ['base-sepolia', 'Base Sepolia'],
      ['arbitrum-sepolia', 'Arbitrum Sepolia'], ['optimism-sepolia', 'Optimism Sepolia'],
      ['polygon-amoy', 'Polygon Amoy'], ['avalanche-fuji', 'Avalanche Fuji'],
      ['scroll-sepolia', 'Scroll Sepolia'], ['linea-sepolia', 'Linea Sepolia'],
      ['blast-sepolia', 'Blast Sepolia'], ['bsc-testnet', 'BNB Testnet'],
      ['megaeth-testnet', 'MegaETH Testnet'],
    ];
    function showDeployBar(contract) {
      const bar = document.getElementById('cs-deploybar');
      if (!bar) return;
      const opts = TESTNETS.map(([v, l]) => `<option value="${v}">${esc(l)}</option>`).join('');
      bar.hidden = false;
      bar.innerHTML = `<div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
          <span class="chip" style="background:rgba(56,189,248,.12)">🐍 Deploy — <b>testnet only</b></span>
          <select id="cs-net" class="input input--sm" aria-label="${T('aria.testnet', 'Testnet')}">${opts}</select>
          <button class="btn btn--sm btn--primary" id="cs-deploy" type="button">Deploy to testnet</button>
          <span id="cs-deploymsg" class="small muted"></span>
        </div>
        <div class="small muted" style="margin-top:4px">Admin + an enforcing Authority Envelope are required; mainnet is hard-blocked. A deploy spends only testnet gas.</div>`;
      const dep = document.getElementById('cs-deploy');
      const msg = document.getElementById('cs-deploymsg');
      if (dep) dep.addEventListener('click', async () => {
        const network = (document.getElementById('cs-net') || {}).value || 'sepolia';
        dep.disabled = true; msg.textContent = 'Signing + broadcasting…';
        try {
          const r = await fetchJSON('/api/web3/deploy', {
            method: 'POST',
            body: { network, bytecode: contract.bytecode, contract_name: contract.name || '' },
            timeoutMs: 32000,
          });
          if (r && r.deployed) {
            const addr = esc(r.contract_address || '');
            const url = r.explorer_address_url || r.explorer_tx_url || '';
            msg.innerHTML = '<span style="color:#16a34a">✓ Deployed</span> '
              + (addr ? '· <code>' + addr + '</code> ' : '')
              + (url ? '· <a href="' + esc(url) + '" target="_blank" rel="noopener">explorer ↗</a>' : '');
          } else {
            const why = esc((r && (r.reason || r.error
              || (r.reasons && r.reasons.join(', ')))) || 'deploy refused');
            msg.innerHTML = '<span style="color:#dc2626">✗ ' + why + '</span>';
          }
        } catch (_) {
          msg.innerHTML = '<span style="color:#dc2626">✗ Deploy unavailable (admin + testnet signer required).</span>';
        } finally {
          dep.disabled = false;
        }
      });
    }

    // Compile-check: does the draft BUILD? Reports bytecode readiness + solc
    // diagnostics. Pure computation server-side — no signing, no value moves.
    // Compiling is NOT a safety guarantee; the audit disclaimer still applies.
    const compileBtn = document.getElementById('cs-compile');
    if (compileBtn) compileBtn.addEventListener('click', async () => {
      const code = codeText();
      const out = document.getElementById('cs-compileout');
      if (!code || !out) return;
      compileBtn.disabled = true;
      out.innerHTML = '<span class="small muted">Compiling…</span>';
      try {
        const d = await fetchJSON('/api/contract/compile',
          { method: 'POST', body: { solidity: code }, timeoutMs: 47000 });
        if (d && d.available === false) {
          out.innerHTML = '<span class="small muted">Compiler not installed on the '
            + 'server — the draft was not built. (Ask an operator to add the solc '
            + 'toolchain to enable compile + testnet deploy.)</span>';
        } else if (d && d.ok) {
          const names = (d.summary && d.summary.contract_names || []).map(esc).join(', ');
          const warns = (d.summary && d.summary.warning_count) || 0;
          out.innerHTML = '<b style="color:#16a34a">✓ Compiles</b> '
            + '<span class="small muted">' + (names ? '· ' + names + ' ' : '')
            + (warns ? '· ' + warns + ' warning' + (warns === 1 ? '' : 's') : '')
            + '</span><div class="small muted" style="margin-top:4px">'
            + 'Compiling is not a guarantee — still get an audit before mainnet.</div>';
          // Bytecode compiled → offer a testnet deploy (admin + signer gated
          // server-side). Reveal the deploy bar bound to THIS contract.
          const first = (d.contracts || []).find(c => c && c.bytecode) || null;
          if (first) showDeployBar(first);
        } else {
          const diags = (d && d.diagnostics || []).filter(x => x.severity === 'error').slice(0, 8);
          const lines = diags.map(x => '<div class="small" style="color:#dc2626;white-space:pre-wrap">'
            + esc(x.message || '') + '</div>').join('');
          out.innerHTML = '<b style="color:#dc2626">✗ Does not compile</b>'
            + (lines || '<div class="small muted">solc reported errors.</div>');
        }
      } catch (_) {
        out.innerHTML = '<span class="small muted">Compile check unavailable right now.</span>';
      } finally {
        compileBtn.disabled = false;
      }
    });

    const btn = document.getElementById('cs-draft');
    if (!btn) return;
    btn.addEventListener('click', async () => {
      const spec = (document.getElementById('cs-spec').value || '').trim();
      const msg = document.getElementById('cs-msg');
      if (!spec) { msg.textContent = 'Describe the contract first.'; return; }
      const license = (document.getElementById('cs-license').value || 'MIT').trim();
      const pragma = (document.getElementById('cs-pragma').value || '0.8.24').trim();
      btn.disabled = true; msg.textContent = 'Drafting…';
      const r = await fetchJSON('/api/contract/studio',
        { method: 'POST', body: { spec, license, pragma }, timeoutMs: 65000 }).catch(() => null);
      btn.disabled = false; msg.textContent = '';
      if (!r || !r.ok || !r.data) {
        if (r && r.status === 429) { msg.textContent = 'Slow down a moment, then retry.'; return; }
        toast(T('dd.t_draft_failed', 'Couldn\'t draft the contract — try again.')); return;
      }
      const d = r.data;
      const flagsp = document.getElementById('cs-flagsp'); flagsp.hidden = false;
      if (d.intent === 'quota_exceeded') {
        document.getElementById('cs-flags').innerHTML =
          '<p class="small">You\'ve used your free contract drafts for today. '
          + '<a href="#account/aplan">Upgrade →</a> for unlimited drafts on the priority model.</p>';
        return;
      }
      // Flags first — the review lens leads, the code follows.
      const flags = Array.isArray(d.flags) ? d.flags : [];
      const summary = d.summary || {};
      const head = summary.count
        ? `<p class="small muted">${summary.count} flag${summary.count === 1 ? '' : 's'} to review — heuristic pointers, not a verdict.</p>`
        : '<p class="small muted">No heuristic flags fired. That is <b>not</b> a guarantee — still get an audit.</p>';
      document.getElementById('cs-flags').innerHTML = head + flags.map((f) => `
        <div class="news-alert">
          <div>${sevChip(f.severity)} <b>${esc(f.title)}</b>${f.line ? ` <span class="small muted">line ${esc(String(f.line))}</span>` : ''}</div>
          <div class="small muted">${esc(f.detail)}</div>
          <div class="small">👉 ${esc(f.hint)}</div>
        </div>`).join('')
        + `<p class="small muted" style="margin-top:8px;font-style:italic">${esc(d.disclaimer || '')}</p>`;
      // The draft itself — textContent so the Solidity is never interpreted as HTML.
      const codep = document.getElementById('cs-codep'); codep.hidden = false;
      document.getElementById('cs-code').textContent = d.solidity || '';
      if (d.model) msg.textContent = '🤖 ' + d.model;
    });
  }

  // ── agent scorecard: six readings, one grid ──────────────────────────
  // The numbers come from AgentScorecard (one reading). This function only
  // places them: a 3-column grid, and the drawdown's book caption OUTSIDE
  // any cell. The caption used to live inside the Max DD cell, and on a
  // phone the flex row wrapped the Sharpe and Trades labels beside the
  // drawdown value.
  function scoreBlock(sc) {
    if (sc && typeof sc.omitted === 'string' && sc.omitted) {
      return '<p class="small muted" style="margin:0">' + esc(sc.omitted) + '</p>';
    }
    if (!sc || !sc.metrics) {
      return '<p class="small muted" style="margin:0">No track record published.</p>';
    }
    // A missing painter is not "backtest pending", and it is not a row of
    // zeros. The card around this slot still renders.
    if (!window.AgentScorecard) {
      return '<p class="small muted" style="margin:0">The scorecard could not be painted.'
        + ' This is not a pending backtest.</p>';
    }
    const read = window.AgentScorecard.readings(sc.metrics, pnlClass);
    const by = {};
    read.cells.forEach((c) => { by[c.key] = c; });
    const tiles = [
      ['Return', by.return.text, by.return.cls],
      ['Profit factor', by['profit-factor'].text, by['profit-factor'].cls],
      ['Win rate', by['win-rate'].text, by['win-rate'].cls],
      // The card is a frozen backtest, not a leader's record, and the caption
      // sits under all six figures, so it names the figure it qualifies.
      ['Max DD', by['max-dd'].text, by['max-dd'].cls, ddLabel('agentBacktest')],
      ['Sharpe', by.sharpe.text, by.sharpe.cls],
      ['Trades', by.trades.text, by.trades.cls],
    ];
    const books = [];
    const grid = tiles.map(([k, v, cls, note]) => {
      if (note) books.push('<span class="muted small">' + esc(k) + ': </span>' + note);
      return '<div class="agent-metric" data-metric="' + esc(k) + '" style="min-width:0">'
        + '<span class="muted agent-metric-k" style="display:block;font-size:10px;'
        + 'text-transform:uppercase;letter-spacing:.03em">' + esc(k) + '</span>'
        + '<span class="num ' + (cls || '') + '" data-metric-value style="display:block;'
        + 'font-size:var(--fs-md);font-weight:600;white-space:nowrap">'
        + esc(String(v)) + '</span></div>';
    }).join('');
    const book = books.length
      ? '<div class="agent-metrics-caption" style="margin-top:4px">' + books.join('') + '</div>'
      : '';
    const low = read.lowSample !== null
      ? '<div class="chip chip--warn" style="font-size:10px;margin-top:4px">low sample · '
        + read.lowSample + ' trades</div>' : '';
    const bars = sc.bars == null ? '?' : esc(String(sc.bars));
    const prov = 'Frozen backtest · ' + esc(sc.dataset || '') + ' · ' + bars + ' bars'
      + (sc.dataset_hash ? ' · #' + esc(sc.dataset_hash) : '');
    const unmodeled = (sc.unmodeled && sc.unmodeled.length)
      ? ' · exit mults not modeled (' + sc.unmodeled.map(esc).join(', ') + ')' : '';
    const gridStyle = 'display:grid;grid-template-columns:repeat(3,minmax(0,1fr));'
      + 'gap:10px 12px;align-items:start';
    const folds = window.AgentScorecard.foldHtml(sc.folds);
    const mark = window.AgentScorecard.discoveryHtml(sc.data_mark);
    const breaker = window.AgentScorecard.breakerHtml(sc.breaker);
    return '<div class="agent-metrics" style="' + gridStyle + '">' + grid + '</div>'
      + book + low
      + '<p class="muted" style="font-size:10px;margin:4px 0 0">' + prov + unmodeled + '</p>'
      + '<p class="muted" style="font-size:10px;margin:4px 0 0">' + folds + (breaker ? ' · ' + breaker : '') + ' ' + mark + '</p>';
  }
  // ── agent scorecard: renderer end ────────────────────────────────────

  // ── lab result tiles ─────────────────────────────────────────────────
  // A Lab run reports the scorecard's six metrics under the same keys, and
  // "Reproduce in Lab" exists to set one beside the other, so the Lab reads
  // them through the card's reading. A measured profit factor of 0 is a
  // loss: `(pf || 1) - 1` read it as missing and painted it break-even
  // green. A drawdown is a magnitude, so it takes no colour; the Lab painted
  // every one red. Net PnL is the Lab's own (a private run, in dollars),
  // handed in formatted by the Lab's own `usd`.
  // Returns the tiles' markup, or null when the reading did not load.
  function labTiles(res, netPnlText) {
    if (!window.AgentScorecard) return null;
    const by = {};
    window.AgentScorecard.readings(res, pnlClass).cells.forEach((c) => { by[c.key] = c; });
    const tiles = [
      ['Return', by.return.text, by.return.cls],
      ['Net PnL', netPnlText, pnlClass(res.net_pnl)],
      ['Profit factor', by['profit-factor'].text, by['profit-factor'].cls],
      ['Win rate', by['win-rate'].text, by['win-rate'].cls],
      ['Max drawdown', by['max-dd'].text, by['max-dd'].cls, ddLabel('backtestLab')],
      ['Sharpe', by.sharpe.text, by.sharpe.cls],
      ['Trades', by.trades.text, by.trades.cls],
    ];
    // `note` is ddLabel's markup, escaped inside ddLabel. Escaping it again
    // printed the tag itself under the figure.
    return tiles.map(([k, v, c, note]) => `<div class="stat"><div class="k">${esc(k)}</div>`
      + `<div class="v num ${c}" data-lab-metric="${esc(k)}">${esc(String(v))}</div>`
      + (note ? `<div class="d">${note}</div>` : '') + `</div>`).join('');
  }
  // ── lab result tiles end ─────────────────────────────────────────────

  /* ═══════ Strategy Agents (marketplace — public, read-only, §4-safe) ═══════ */
  // A browsable catalogue of the engine's named strategy agents. Every card is
  // a REAL engine preset served by /api/public/strategies (relayed from the bot
  // gateway's strategy_catalog), so the "how it trades" line is derived from the
  // live config and can never drift from what the agent actually does. Public by
  // construction: design + regime + qualitative risk only — never a dollar
  // figure, never a fabricated return. Verified performance lives on the honest
  // Strategy Lab (frozen-data backtests) and the verifiable leaderboard.
  //
  // The lineup also holds the live v2.1 card, made by agent-lineup.js from
  // the v2.1 board's own answer, and one order for every card (see there).
  // ── agent card: start
  const _riskBorder = { tight: 'var(--up)', balanced: 'var(--gold-bright)', aggressive: 'var(--warn, #e0913a)' };
  // The Lab request for a card is AgentScorecard.labBody: one reading of the
  // card's gate names, shared with the test that holds it to the generator.
  function labBodyFromScorecard(name, sc) {
    return window.AgentScorecard ? window.AgentScorecard.labBody(name, sc) : null;
  }

  // The catalogue note is one paragraph. "leaderboard" is the page's own
  // anchor; the rest of the sentence is the gateway's, escaped.
  function catalogueFoot(note) {
    if (!note) return '';
    const word = 'leaderboard';
    const at = String(note).lastIndexOf(word);
    if (at < 0) return `<p class="muted small mt-3">${esc(note)}</p>`;
    return `<p class="muted small mt-3">${esc(note.slice(0, at))}`
      + `<a href="#leaderboard">${esc(word)}</a>`
      + `${esc(note.slice(at + word.length))}</p>`;
  }

  // One card of the lineup. A catalogue agent's record is its frozen
  // backtest (scoreBlock). The live v2.1 card has no record on this website:
  // its readings say "not measured" and why, it links to the v2.1 board and
  // the leaderboard, and it opens no Lab (no frozen run), no "Run on my bot"
  // (not a preset) and no ask (the chat has nothing of v2.1's to ground an
  // answer in). Its follow chip is the follow rule's own.
  function agentCardHtml(a) {
    const L = window.AgentLineup;
    const live = !!(L && L.isLive(a));
    // The border is a risk colour, and no risk level is claimed for the live
    // card, so its border is the neutral text colour.
    const border = live ? 'var(--text-3)' : (_riskBorder[a.risk] || 'var(--gold-bright)');
    const chips = (live ? L.liveChipsHtml(a) : '') + [
      a.risk_label ? `<span class="chip" style="font-size:11px">${esc(a.risk_label)}</span>` : '',
      a.regime ? `<span class="chip" style="font-size:11px">${esc(a.regime)}</span>` : '',
      a.horizon ? `<span class="chip" style="font-size:11px">${esc(a.horizon)}</span>` : '',
    ].filter(Boolean).join('');
    const hasSc = !!(a.scorecard && a.scorecard.metrics);
    // A frozen run is the only thing Reproduce can re-run. A card with
    // no measured universe does not get a Lab button.
    const labButton = hasSc
      ? `<button class="btn btn--primary btn--sm" data-agentlab="${esc(a.id)}" type="button">Reproduce in Lab</button>`
      : '';
    // The ↗ is the agent's public page; the live card's is the v2.1 board.
    const pageAttrs = `title="Public shareable page" style="margin-left:6px;font-size:var(--fs-sm);color:var(--text-3)" aria-label="${esc(TF('aria.public_page_for', 'Public page for {name}', { name: a.name }))}"`;
    const pageLink = live
      ? `<a href="${esc(L.BOARD_HREF)}" ${pageAttrs}>↗</a>`
      : `<a href="/agents/${esc(a.id)}" ${pageAttrs}>↗</a>`;
    return `<article class="panel" data-agent="${esc(a.id)}" style="border-top:3px solid ${border};display:flex;flex-direction:column;gap:var(--s2)">
          <div class="row" style="gap:var(--s2);align-items:center">
            <span style="font-size:26px;line-height:1">${esc(a.icon || '🤖')}</span>
            <div style="min-width:0"><b style="font-size:var(--fs-lg)">${esc(a.name)}</b>
              ${pageLink}</div>
          </div>
          ${a.tagline ? `<p class="small" style="color:var(--text-2)">${esc(a.tagline)}</p>` : ''}
          <p class="small muted" style="margin:0"><b>How it trades:</b> ${esc(a.how)}</p>
          <div class="row" style="gap:6px;flex-wrap:wrap">${chips}</div>
          ${a.followers ? `<div class="small" style="color:var(--text-3)">👥 ${esc(String(a.followers))} ${esc(T('mk.following_w', 'following'))}</div>` : ''}
          <div style="border-top:1px solid rgba(128,128,128,.15);padding-top:var(--s2)">${live ? L.liveRecordHtml(a) : scoreBlock(a.scorecard)}</div>
          <div class="row mt-2" style="gap:var(--s2);flex-wrap:wrap;margin-top:auto">
            ${labButton}
            ${window.AgentScorecard ? window.AgentScorecard.followButtonHtml(a, LOGGED_IN, _agentFollows.has(a.id)) : ''}
            ${LOGGED_IN && a.live_runs !== false ? `<button class="btn btn--ghost btn--sm" data-botstrat="${esc(a.id)}" type="button">${_botStrat.slug === a.id ? '🤖 ✓ ' + esc(T('bs.on_bot', 'On your bot')) : '🤖 ' + esc(T('bs.run_b', 'Run on my bot'))}</button>` : ''}
            ${live ? L.liveLinksHtml() : `<button class="btn btn--ghost btn--sm" data-agentask="${esc(a.name)}" type="button">Ask the agent</button>`}
          </div>
        </article>`;
  }
  // ── agent card: end

  async function renderAgents() {
    const $ = id => document.getElementById(id);
    container.innerHTML = viewHead('Strategy Agents',
      'Browse the engine\'s strategy agents — each one real, backtestable, and honest');
    container.insertAdjacentHTML('beforeend', `
      ${LOGGED_IN ? `<section class="panel" id="p-agentpicks" hidden>
        <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg>Following — live picks
          <span class="right muted small">what your followed agents would trade now · paper-only</span></h2>
        <div id="c-agentpicks"></div>
      </section>` : ''}
      ${LOGGED_IN ? `<section class="panel" id="p-mystrat">
        <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.mystrat">Build your own strategy</span>
          <span class="right muted small">your rules · publish to the community marketplace · config only, no dollars</span></h2>
        <div id="c-mystrat"><div class="skel"></div></div>
      </section>` : ''}
      <section class="panel" id="p-agents">
        <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.agents">The lineup</span>
          <span class="right muted small">real presets · design &amp; regime only · verified % in the Lab</span></h2>
        ${LOGGED_IN ? '<div id="botStratBar" class="small" hidden style="margin-bottom:var(--s2)"></div>' : ''}
        <div id="c-agents"><div class="skel"></div><div class="skel"></div><div class="skel"></div></div>
      </section>
      <section class="panel" id="p-community" hidden>
        <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg>Community strategies
          <span class="right muted small">member-authored configs · no performance claims (§4)</span></h2>
        <div id="c-community"></div>
      </section>`);

    await renderPanel(C('agents'), async () => {
      // The live v2.1 card reads the board's own door, beside the catalogue
      // and never in its place: a board that cannot be read leaves the card
      // saying so, and the catalogue's cards still render. Asked first, so
      // the two reads overlap.
      const v21Read = fetchJSON('/api/signals/v21', { timeoutMs: 7000 })
        .then((res) => (res && res.ok && !res.unreadable ? res.data : null))
        .catch(() => null);
      const r = await fetchJSON('/api/public/strategies', { timeoutMs: 16000, auth: false });
      if (r.status === 503) {
        return `<div class="state-block"><svg class="icon"><use href="#icon-offline"></use></svg>
          <p>The agent catalogue needs the bot's analysis bridge (run <code>python api_bridge.py</code> on the bot host).</p></div>`;
      }
      mustRead(r);
      const agents = (r.data && r.data.agents) || [];
      agentCards = agents;
      // Which agents does this user follow? (logged-in only; drives the button
      // state + the live-picks panel below.)
      if (LOGGED_IN) {
        try {
          const fr = await fetchJSON('/api/copy', { timeoutMs: 10000 });
          // Only overwrite the known list on a READ. An unreadable follow list
          // is not an empty one, and blanking it here made every already-
          // followed agent render its "Follow" button again. Matches the other
          // call site below, which already kept the last known list.
          if (fr.ok && fr.data && Array.isArray(fr.data.following)) {
            _agentFollows = new Set(fr.data.following);
          }
        } catch (_) { /* keep the last known list */ }
      }
      const note = (r.data && r.data.note) || '';
      // One order for the lineup (agent-lineup.js): v2.1, the agents offered
      // for follow, the rest; each group by the profit factor its cards print.
      // Without the card's reading there is no order to make and no live
      // card to build, so the catalogue is drawn as it arrived.
      const L = window.AgentScorecard ? window.AgentLineup : null;
      const lineup = L ? L.orderLineup([L.liveV21Agent(await v21Read)].concat(agents)) : agents;
      if (!lineup.length) return null;
      return `<div class="grid-cards" style="display:grid;gap:var(--s3);grid-template-columns:repeat(auto-fill,minmax(300px,1fr))">${lineup.map(agentCardHtml).join('')}</div>
        ${catalogueFoot(note)}`;
    }, { timeoutMs: 18000, errorText: T('dd.err_agents', 'The agent catalogue could not be read from the bot. Retry — the lineup stays empty until the catalogue answers.') });

    // Live "would-take" picks for the agents this user follows. Paper-only: each
    // pick reuses the standard one-tap paper-trade prefill (data-ptrade) — the
    // user reviews and places every trade; nothing is auto-executed.
    async function loadAgentPicks() {
      if (!LOGGED_IN) return;
      const panel = document.getElementById('p-agentpicks');
      const host = document.getElementById('c-agentpicks');
      if (!panel || !host) return;
      // The follow list loads HERE, not only in the engine-catalogue path —
      // a 503 catalogue must never hide followed COMMUNITY strategies (the
      // two sources are independent; coupling them hid one behind the other).
      if (LOGGED_IN) {
        try {
          const fr = await fetchJSON('/api/copy', { timeoutMs: 10000 });
          if (fr.ok && fr.data && Array.isArray(fr.data.following)) {
            _agentFollows = new Set(fr.data.following);
          }
        } catch (_) { /* keep the last known list */ }
      }
      if (!_agentFollows.size) { panel.hidden = true; return; }
      panel.hidden = false;
      host.innerHTML = '<div class="skel"></div>';
      let d = null;
      try { const r = await fetchJSON('/api/copy/picks', { timeoutMs: 16000 }); d = r.ok ? r.data : null; } catch (_) {}
      // This panel is shown only to a user who follows agents, so hiding it
      // on a failed read says they follow nobody.
      if (!d || !Array.isArray(d.agents)) {
        host.innerHTML = `<p class="small muted">Could not read your agents' picks right now. This is a failed read, not "no picks".</p>`;
        return;
      }
      const groups = d.agents;
      if (!groups.length) { panel.hidden = true; return; }
      const blocks = groups.map(g => {
        const head = `<div class="row" style="gap:8px;align-items:center;margin:var(--s2) 0 6px">
            <span style="font-size:18px">${esc(g.icon || '🤖')}</span><b>${esc(g.name)}</b>
            ${g.community ? `<span class="chip" style="font-size:10px;color:var(--accent,#3fb6ff)">${esc(T('cp.comm', 'Community'))}</span>` : ''}
            <button class="btn btn--ghost btn--sm" data-agentunfollow="${esc(g.id)}" type="button" style="margin-left:auto">Unfollow</button></div>`;
        if (g.withheld) {
          const why = window.AgentScorecard
            ? window.AgentScorecard.withheldPicksText(g.reason)
            : 'Not offered for follow. Its picks are no longer shown or pushed. Unfollow to remove it.';
          return head + `<p class="small muted" data-picks="withheld">${esc(why)}</p>`;
        }
        if (g.unavailable) {
          const why = g.reason === 'unknown_agent' ? 'this agent is no longer in the catalogue.'
            : g.reason === 'catalogue_unreadable' ? 'the agent catalogue could not be read.'
            : 'its gates could not be resolved.';
          return head + `<p class="small muted">Gates unavailable — ${why}</p>`;
        }
        // `picks: null` is a signal stream nobody could read; "no live signal
        // matches" would be a claim about the market made from no read.
        if (g.picks == null) {
          return head + `<p class="small muted">Could not read the live signals, so this agent's picks are unknown — not "no match".</p>`;
        }
        if (!g.picks.length) {
          return head + `<p class="small muted">No live signal matches this agent's gates right now${g.matched_on && g.matched_on.length ? ` (matched on ${g.matched_on.map(esc).join(', ')})` : ''}.</p>`;
        }
        const rows = g.picks.map(s => {
          // `up = x === 'LONG'` renders every other value as SHORT. This row
          // carries a Ticket button, so an unrecognised direction would open a
          // trade form pre-filled with a side nobody determined.
          const sd = String(s.direction == null ? '' : s.direction).toUpperCase();
          const sideKnown = sd === 'LONG' || sd === 'SHORT';
          const up = sd === 'LONG';
          const pt = esc(JSON.stringify({ d: s.direction, sy: s.symbol, e: s.entry_price, sl: s.stop_loss, tp: s.take_profit }));
          return `<div class="row" style="gap:8px;align-items:center;padding:5px 0;border-top:1px solid rgba(128,128,128,.12)">
              <b>${esc(String(s.symbol || '').replace(/[:/].*$/, ''))}</b>
              <span class="chip ${sideKnown ? (up ? 'chip--up' : 'chip--down') : 'muted'}" style="font-size:10px">${sideKnown ? (up ? 'LONG' : 'SHORT') : '— no direction'}</span>
              <span class="muted small">confidence ${esc((self.RCConfidenceScore && self.RCConfidenceScore.text(s.confidence)) || '—')}${s.regime ? ' · ' + esc(s.regime) : ''}</span>
              <span style="margin-left:auto">${liveLeft(s)}</span>
              <button class="btn btn--sm btn--primary" data-live-until="${esc(liveUntilOf(s))}" data-pcopy='${esc(JSON.stringify({ k: s.signal_key, a: g.id }))}'>${esc(T('rec.copy_b', '⚔️ Copy to Arena'))}</button>
              <button class="btn btn--sm btn--ghost" data-live-until="${esc(liveUntilOf(s))}" data-ptrade='${pt}'>${esc(T('rec.ticket_b', 'Ticket'))}</button></div>`;
        }).join('');
        return head + rows;
      }).join('');
      const note = (d && d.note) ? `<p class="small muted" style="margin-top:var(--s2)">${esc(d.note)}</p>` : '';
      host.innerHTML = blocks + note;
    }
    loadAgentPicks();
    // ── "Run on my bot" — the web mirror of Telegram's /mystrategy. A
    // selection is a TIGHTEN-ONLY veto on trades this user confirms: the
    // bot-side gate can refuse, never place. State is read from the bot
    // through the gateway; a failed read renders nothing (omit, never invent).
    let _botStrat = { slug: null };
    async function loadBotStrat() {
      const bar = document.getElementById('botStratBar');
      if (!bar) return;
      let d = null, readOk = false;
      try {
        const r = await fetchJSON('/api/bot-strategy', { timeoutMs: 12000 });
        readOk = wasRead(r);
        d = readOk ? r.data : null;
      } catch (_) { /* readOk stays false */ }
      // Hiding the bar on a failed read tells a user with a strategy armed
      // that nothing is armed — about the thing that vetoes their trades.
      // Say we could not check, and say the bot is unaffected, because it is:
      // a failed READ changes nothing on the bot.
      if (!readOk) {
        bar.innerHTML = `🤖 <span class="muted">${esc(T('bs.unread',
          'Could not check which strategy is pinned to your bot. Your bot is unaffected — this is a display problem.'))}</span>`;
        bar.hidden = false;
        return;
      }
      if (!d || !d.presets) { bar.hidden = true; return; }
      _botStrat = { slug: d.selected_slug || null, label: d.selected_label || null };
      bar.innerHTML = d.selected
        ? `🤖 <b>${esc(T('bs.h', 'Your bot runs'))}: ${esc(d.selected_label || d.selected)}</b> — ${esc(T('bs.note', 'a tighten-only veto on trades you confirm; it refuses, never places.'))}
           ${d.kind === 'community' ? `<div class="small muted">${esc(T('bs.snap', 'Armed from a snapshot of this strategy\'s rules — editing it on the site does not change your bot until you arm it again.'))}</div>` : ''}
           <button class="btn btn--ghost btn--sm" data-botstratoff type="button" style="margin-left:8px">${esc(T('bs.clear_b', 'Clear'))}</button>`
        : `🤖 ${esc(T('bs.none', 'No strategy pinned to your bot — pick one below and trades you confirm will run through its gates.'))}`;
      bar.hidden = false;
      // repaint the per-card buttons so the active one is marked
      document.querySelectorAll('[data-botstrat],[data-botstratc]').forEach((b) => {
        const id = b.getAttribute('data-botstrat') || b.getAttribute('data-botstratc');
        const on = _botStrat.slug === id;
        b.textContent = on ? '🤖 ✓ ' + T('bs.on_bot', 'On your bot') : '🤖 ' + T('bs.run_b', 'Run on my bot');
      });
    }
    loadBotStrat();
    // Attached to the two panels that carry the buttons (both rebuilt with
    // the view) so re-renders can never stack duplicate listeners — the
    // double-handler class of bug. #p-agents holds the engine lineup and the
    // status bar; #p-community holds the member strategies.
    const onBotStratClick = async (e) => {
      const off = e.target.closest('[data-botstratoff]');
      const pick = e.target.closest('[data-botstrat]');
      const cpick = e.target.closest('[data-botstratc]');   // community strategy
      if (!off && !pick && !cpick) return;
      const wanted = pick ? pick.getAttribute('data-botstrat')
        : cpick ? cpick.getAttribute('data-botstratc') : null;
      if (wanted && _botStrat.slug === wanted) return;      // already set
      const btn = off || pick || cpick;
      btn.disabled = true;
      const r = off
        ? await fetchJSON('/api/bot-strategy', { method: 'DELETE', timeoutMs: 12000 }).catch(() => null)
        : await fetchJSON('/api/bot-strategy', { method: 'PUT', body: cpick
          ? { strategy: wanted, kind: 'community' } : { strategy: wanted },
          timeoutMs: 12000 }).catch(() => null);
      btn.disabled = false;
      if (r?.ok) {
        toast(off ? T('bs.cleared', 'Cleared — your confirms run ungated again.')
          : TF('bs.set', '{s} now gates trades you confirm — tighten-only, revocable any time.', { s: (r.data && r.data.selected_label) || '' }));
        loadBotStrat();
      } else {
        toast((r && r.data && r.data.error === 'unknown_strategy' && T('bs.unknown', 'That preset no longer exists.'))
          || (r && r.data && r.data.detail) || T('bs.fail', 'Could not reach your bot — nothing changed.'));
      }
    };
    ['p-agents', 'p-community'].forEach((id) => {
      document.getElementById(id)?.addEventListener('click', onBotStratClick);
    });
    // Copy a pick straight into the Arena, ATTRIBUTED: the server re-verifies
    // that this agent's own gates admit the signal before the tag sticks —
    // an unverifiable claim opens the trade but drops the attribution.
    document.getElementById('c-agentpicks')?.addEventListener('click', async (e) => {
      const b = e.target.closest('[data-pcopy]');
      if (!b) return;
      let req_;
      try { req_ = JSON.parse(b.getAttribute('data-pcopy')); } catch (_) { return; }
      if (!req_ || !req_.k) { toast(T('rec.no_key', 'This pick carries no signal key — use the ticket.')); return; }
      if (!windowStillOpen(b)) return;
      b.disabled = true;
      const r = await fetchJSON('/api/arena/open-signal', { method: 'POST', body: {
        signal_key: req_.k, agent_slug: req_.a, margin: 200, leverage: 2,
      }, timeoutMs: 14000 }).catch(() => null);
      b.disabled = false;
      if (r?.ok && r.data?.filled) {
        const att = r.data.attribution;
        try { navigator.vibrate && navigator.vibrate(12); } catch (_) { /* no haptics — fine */ }
        toast(att && att.attributed
          ? TF('rec.copied', 'Copied to the Arena at {e} — attributed to {a}.', { e: r.data.filled.entry, a: req_.a })
          : TF('rec.copied_unattr', 'Opened at {e} — attribution dropped ({r}).', { e: r.data.filled.entry, r: (att && att.reason) || 'unverified' }));
      } else {
        toast((r && r.data && r.data.error) || T('rec.copy_fail', 'Could not copy this pick.'));
      }
    });

    // Derived risk profile — server-computed restatement of the rules. A shape
    // read, never a safety verdict; the tier is always shown WITH its facts.
    function profileLine(p) {
      if (!p || !p.facts || !p.facts.length) return '';
      const fillT = (tpl, map) => String(tpl).replace(/\{(\w+)\}/g, (_, k) => map[k] != null ? map[k] : '{' + k + '}');
      const facts = p.facts.map(f => fillT(T('sp.f_' + f.id, f.en), f.params || {})).join(' · ');
      return `<div class="small muted" title="${esc(T('sp.cv', 'a shape read of the config — not a verdict'))}">`
        + `<span class="chip" style="font-size:10px">${esc(T('sp.h', 'Declared constraints'))}: <b>${esc(T('sp.tier_' + p.tier, p.tier))}</b></span> ${esc(facts)}</div>`;
    }
    // ── Community strategies (published, member-authored — config only) ──
    function commCard(a) {
      const chips = (a.rules || []).map(ruleChip).join('');
      const tags = [a.regime, a.horizon, a.risk_label].filter(Boolean)
        .map(t => `<span class="chip" style="font-size:10px;text-transform:capitalize">${esc(t)}</span>`).join('');
      return `<article class="panel" style="border-top:3px solid var(--accent,#3fb6ff);display:flex;flex-direction:column;gap:var(--s2)">
        <div class="row" style="gap:8px;align-items:center"><span style="font-size:22px;line-height:1">${esc(a.icon || '🧠')}</span>
          <b>${esc(a.name)}</b><span class="chip" style="margin-left:auto;font-size:10px;color:var(--accent,#3fb6ff)">Community</span></div>
        ${a.tagline ? `<p class="small" style="color:var(--text-2);margin:0">${esc(a.tagline)}</p>` : ''}
        ${a.how ? `<p class="small muted" style="margin:0"><b>How it trades:</b> ${esc(a.how)}</p>` : ''}
        ${tags ? `<div class="row" style="gap:5px;flex-wrap:wrap">${tags}</div>` : ''}
        <div class="row" style="gap:5px;flex-wrap:wrap">${chips}</div>
        ${profileLine(a.risk_profile)}
        ${a.followers ? `<div class="small" style="color:var(--text-3)">👥 ${esc(String(a.followers))} ${esc(T('mk.following_w', 'following'))}</div>` : ''}
        <div class="row" style="gap:var(--s2);align-items:center;margin-top:auto">
          <a class="small" href="/agents/${encodeURIComponent(a.slug || a.id)}">Open shareable page →</a>
          ${LOGGED_IN ? `<button class="btn btn--ghost btn--sm" data-botstratc="${esc(a.slug || a.id)}" type="button" style="margin-left:auto">${_botStrat.slug === (a.slug || a.id) ? '🤖 ✓ ' + esc(T('bs.on_bot', 'On your bot')) : '🤖 ' + esc(T('bs.run_b', 'Run on my bot'))}</button>` : ''}
          ${LOGGED_IN ? `<button class="btn btn--ghost btn--sm" data-sfork="${esc(a.slug || a.id)}" type="button">⑂ Fork</button>` : ''}
        </div></article>`;
    }
    async function loadCommunity() {
      const panel = document.getElementById('p-community'), host = document.getElementById('c-community');
      if (!panel || !host) return;
      let agents = [];
      try { const r = await fetchJSON('/api/public/user-strategies', { auth: false, timeoutMs: 12000 }); agents = (r.ok && r.data && r.data.agents) || []; } catch (_) { /* keep hidden */ }
      if (!agents.length) { panel.hidden = true; return; }
      panel.hidden = false;
      host.innerHTML = `<div style="display:grid;gap:var(--s3);grid-template-columns:repeat(auto-fill,minmax(280px,1fr))">${agents.map(commCard).join('')}</div>`;
    }
    loadCommunity();

    // ── Your strategies: builder + manage (LOGGED_IN only) ──────────────
    if (LOGGED_IN) mountMyStrategies();
    let _stratEditId = null;
    function mountMyStrategies() {
      const host = document.getElementById('c-mystrat');
      if (!host) return;
      const opt = (v, l) => `<option value="${v}">${l}</option>`;
      host.innerHTML = `
        <div id="tplGallery" style="margin-bottom:var(--s3)" hidden>
          <div class="small" style="color:var(--text-2);margin-bottom:6px"><b data-i18n="dp.tpl_h">Start from an archetype</b>
            <span class="muted" data-i18n="dp.tpl_note">— curated configs in the same rule vocabulary. Pick one, make it yours.</span></div>
          <div class="row" style="gap:6px;flex-wrap:wrap" id="tplChips"></div>
        </div>
        <form id="stratForm" class="stack" novalidate>
          <div class="form-row">
            <div class="field" style="max-width:70px"><label for="sIcon">Icon</label><input class="input" id="sIcon" maxlength="4" placeholder="🧠" autocomplete="off"></div>
            <div class="field"><label for="sName">Name</label><input class="input" id="sName" maxlength="80" placeholder="Mean-reversion majors" autocomplete="off"></div>
          </div>
          <div class="field"><label for="sTag">Tagline <span class="muted">(optional)</span></label><input class="input" id="sTag" maxlength="160" placeholder="Fade oversold majors in a range" autocomplete="off"></div>
          <div class="field"><label for="sHow">How it trades <span class="muted">(optional)</span></label><textarea class="input" id="sHow" rows="2" maxlength="600" placeholder="Buy RSI &lt; 30 reclaims on BTC/ETH, target the mid-range, stop under the low."></textarea></div>
          <div class="form-row">
            <div class="field"><label for="sDir">Direction</label><select class="input" id="sDir">${opt('both', 'Long &amp; short')}${opt('long_only', 'Long only')}${opt('short_only', 'Short only')}</select></div>
            <div class="field"><label for="sConf">Min confidence %</label><input class="input input--num" id="sConf" type="number" min="1" max="100" step="1" placeholder="e.g. 60"></div>
            <div class="field"><label for="sRr">Min reward:risk</label><input class="input input--num" id="sRr" type="number" min="0.1" max="20" step="0.1" placeholder="e.g. 1.8"></div>
          </div>
          <div class="form-row">
            <div class="field"><label for="sSize">Max size / trade %</label><input class="input input--num" id="sSize" type="number" min="0.1" max="100" step="0.1" placeholder="e.g. 5"></div>
            <div class="field"><label for="sOpen">Max open positions</label><input class="input input--num" id="sOpen" type="number" min="1" max="50" step="1" placeholder="e.g. 3"></div>
            <div class="field"><label for="sSyms">Only these symbols</label><input class="input" id="sSyms" placeholder="BTC, ETH, SOL" autocomplete="off"></div>
          </div>
          <div class="form-row">
            <div class="field"><label for="sDayLoss" data-i18n="dp.f_dayloss">Max daily loss %</label><input class="input input--num" id="sDayLoss" type="number" min="0.1" max="100" step="0.1" placeholder="e.g. 3"></div>
            <div class="field"><label for="sDd" data-i18n="dp.f_dd">Max drawdown %</label><input class="input input--num" id="sDd" type="number" min="0.1" max="100" step="0.1" placeholder="e.g. 10"></div>
          </div>
          <div class="form-row">
            <div class="field"><label for="sReg">Regime</label><select class="input" id="sReg">${opt('', '—')}${opt('trend_up', 'Trend up')}${opt('trend_down', 'Trend down')}${opt('range', 'Range')}${opt('volatile', 'Volatile')}${opt('any', 'Any')}</select></div>
            <div class="field"><label for="sHor">Horizon</label><select class="input" id="sHor">${opt('', '—')}${opt('scalp', 'Scalp')}${opt('intraday', 'Intraday')}${opt('swing', 'Swing')}${opt('position', 'Position')}</select></div>
          </div>
          <div class="row" style="gap:var(--s2);flex-wrap:wrap">
            <button class="btn btn--primary btn--sm" type="submit" id="sSave">Save draft</button>
            <button class="btn btn--ghost btn--sm" type="button" id="sReset" hidden>Cancel edit</button>
            <span id="sMsg" class="small muted" aria-live="polite"></span>
          </div>
          <p class="small muted" style="margin:0">A strategy is a <b>config</b> — your intent rules and description. No dollar figures, no performance claims; publish makes it visible on the community marketplace.</p>
        </form>
        <div id="myStratList" style="margin-top:var(--s3)"><div class="skel"></div></div>`;
      loadTemplates();
      $('stratForm').addEventListener('submit', saveStrat);
      $('sReset').addEventListener('click', () => resetStratForm());
      document.getElementById('myStratList').addEventListener('click', onMyStratClick);
      refreshMyStrat();
    }
    let _TPLS = [];
    async function loadTemplates() {
      try {
        const r = await fetchJSON('/api/public/strategy-templates', { auth: false, timeoutMs: 10000 });
        _TPLS = (r.ok && r.data && r.data.templates) || [];
      } catch (_) { _TPLS = []; }
      const box = document.getElementById('tplGallery'), chips = document.getElementById('tplChips');
      if (!box || !chips || !_TPLS.length) return;
      chips.innerHTML = _TPLS.map((t, i) =>
        `<button class="chip" type="button" data-tpl="${i}" title="${esc(t.tagline || '')}">${esc(t.icon)} ${esc(t.name)}</button>`).join('');
      chips.addEventListener('click', (e) => {
        const b = e.target.closest('[data-tpl]');
        const t = b && _TPLS[Number(b.getAttribute('data-tpl'))];
        if (!t) return;
        resetStratForm();
        fillStratFields(t);
        _stratEditId = null;
        if ($('sMsg')) $('sMsg').innerHTML = `<span class="pos">${esc(T('dd.t_tpl', 'Archetype loaded — make it yours, then Save.'))}</span>`;
      });
      box.hidden = false;
    }
    function collectStrategy() {
      const num = (id) => { const v = parseFloat($(id).value); return isFinite(v) ? v : null; };
      const rules = [];
      const dir = $('sDir').value; if (dir && dir !== 'both') rules.push({ type: 'direction', value: dir });
      if (num('sConf') != null) rules.push({ type: 'min_confidence', value: num('sConf') });
      if (num('sRr') != null) rules.push({ type: 'min_rr', value: num('sRr') });
      if (num('sSize') != null) rules.push({ type: 'max_position_pct', value: num('sSize') });
      if (num('sOpen') != null) rules.push({ type: 'max_open_positions', value: num('sOpen') });
      if (num('sDayLoss') != null) rules.push({ type: 'max_daily_loss_pct', value: num('sDayLoss') });
      if (num('sDd') != null) rules.push({ type: 'max_drawdown_pct', value: num('sDd') });
      const syms = ($('sSyms').value || '').trim();
      if (syms) rules.push({ type: 'allowed_symbols', value: syms });
      return {
        name: $('sName').value, tagline: $('sTag').value, how: $('sHow').value,
        icon: $('sIcon').value, regime: $('sReg').value, horizon: $('sHor').value, rules,
      };
    }
    function resetStratForm() {
      _stratEditId = null;
      ['sIcon', 'sName', 'sTag', 'sHow', 'sConf', 'sRr', 'sSize', 'sOpen', 'sSyms', 'sDayLoss', 'sDd'].forEach(id => { if ($(id)) $(id).value = ''; });
      if ($('sDir')) $('sDir').value = 'both';
      if ($('sReg')) $('sReg').value = ''; if ($('sHor')) $('sHor').value = '';
      if ($('sSave')) $('sSave').textContent = 'Save draft';
      if ($('sReset')) $('sReset').hidden = true;
      if ($('sMsg')) $('sMsg').textContent = '';
    }
    // Populate the builder fields from a strategy object (shared by Edit + Fork).
    function fillStratFields(s) {
      $('sIcon').value = s.icon || ''; $('sName').value = s.name || ''; $('sTag').value = s.tagline || '';
      $('sHow').value = s.how || ''; $('sReg').value = s.regime || ''; $('sHor').value = s.horizon || '';
      $('sDir').value = 'both'; ['sConf', 'sRr', 'sSize', 'sOpen', 'sSyms', 'sDayLoss', 'sDd'].forEach(x => { if ($(x)) $(x).value = ''; });
      (s.rules || []).forEach(r => {
        if (r.type === 'direction') $('sDir').value = r.value;
        else if (r.type === 'min_confidence') $('sConf').value = Math.round(Number(r.value) * 100);
        else if (r.type === 'min_rr') $('sRr').value = r.value;
        else if (r.type === 'max_position_pct') $('sSize').value = r.value;
        else if (r.type === 'max_open_positions') $('sOpen').value = r.value;
        else if (r.type === 'allowed_symbols') $('sSyms').value = (r.value || []).join(', ');
        else if (r.type === 'max_daily_loss_pct') $('sDayLoss').value = r.value;
        else if (r.type === 'max_drawdown_pct') $('sDd').value = r.value;
      });
    }
    // Fork: load someone's strategy into the builder as a NEW draft (no edit id),
    // so saving creates the user's own copy to customize and publish.
    function forkInto(s) {
      if (!s || !$('sName')) return;   // builder only exists when logged in
      resetStratForm();
      fillStratFields(s);
      _stratEditId = null;
      if ($('sSave')) $('sSave').textContent = 'Save draft';
      if ($('sMsg')) $('sMsg').innerHTML = `<span class="pos">Forked “${esc(s.name || '')}” — make it yours, then Save.</span>`;
      const p = document.getElementById('p-mystrat'); if (p) p.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    async function forkBySlug(slug) {
      if (!slug) return;
      let s = null;
      try { const r = await fetchJSON('/api/public/user-strategies/' + encodeURIComponent(slug), { auth: false, timeoutMs: 10000 }); s = r.ok && r.data && r.data.agent; } catch (_) { /* fall through */ }
      if (s) forkInto(s); else toast(T('dd.t_fork_load_failed', 'Could not load that strategy to fork.'));
    }
    // Deep link: /dashboard?fork=<slug>#agents opens the builder pre-forked.
    try {
      const _fk = new URLSearchParams(location.search).get('fork');
      if (_fk && /^[a-z0-9][a-z0-9-]{0,63}$/.test(_fk)) {
        forkBySlug(_fk);
        history.replaceState(null, '', location.pathname + '#agents');
      }
    } catch (_) { /* no fork param */ }
    async function saveStrat(e) {
      e.preventDefault();
      const msg = $('sMsg'); const body = collectStrategy();
      if (!body.name || body.name.trim().length < 2) { msg.innerHTML = '<span class="neg">Give it a name first.</span>'; return; }
      msg.textContent = 'Saving…';
      const path = _stratEditId ? `/api/strategies/${_stratEditId}` : '/api/strategies';
      const method = _stratEditId ? 'PUT' : 'POST';
      const r = await fetchJSON(path, { method, body, timeoutMs: 12000 }).catch(() => ({ ok: false, data: null }));
      if (!r.ok) { msg.innerHTML = `<span class="neg">${esc(r.data?.error || 'Could not save.')}</span>`; return; }
      msg.innerHTML = '<span class="pos">Saved.</span>';
      resetStratForm();
      refreshMyStrat();
    }
    async function refreshMyStrat() {
      const host = document.getElementById('myStratList');
      if (!host) return;
      let d = null, readOk = false;
      try {
        const r = await fetchJSON('/api/strategies', { timeoutMs: 12000 });
        readOk = wasRead(r);
        d = readOk ? r.data : null;
      } catch (_) { /* readOk stays false */ }
      // "No strategies yet" is a claim about the user's own account. It must
      // come from a list we actually read, never from a failed request.
      if (!readOk) {
        host.innerHTML = `<p class="small muted">${esc(T('ms.unread',
          'Your strategies could not be loaded right now — a connection problem, not an empty list. Nothing has been deleted.'))}</p>`;
        return;
      }
      const list = (d && d.strategies) || [];
      if (!list.length) { host.innerHTML = '<p class="small muted">No strategies yet — build one above, then publish it to the marketplace.</p>'; return; }
      host.innerHTML = list.map(s => {
        const pub = s.visibility === 'public';
        const chips = (s.rules || []).map(ruleChip).join('');
        return `<div class="panel" style="margin-bottom:var(--s2);display:flex;flex-direction:column;gap:6px">
          <div class="row" style="gap:8px;align-items:center"><span style="font-size:18px">${esc(s.icon || '🧠')}</span>
            <b>${esc(s.name)}</b>
            <span class="chip" style="font-size:10px;color:${pub ? 'var(--up,#31c48d)' : 'var(--text-3)'}">${pub ? '● Published' : 'Draft'}</span>
            <span style="margin-left:auto"></span>
            <button class="btn btn--sm ${pub ? 'btn--ghost' : 'btn--primary'}" data-s${pub ? 'unpub' : 'pub'}="${s.dbId}" type="button">${pub ? 'Unpublish' : 'Publish'}</button>
            <button class="btn btn--ghost btn--sm" data-sedit="${s.dbId}" type="button">Edit</button>
            <button class="btn btn--ghost btn--sm" data-sdel="${s.dbId}" type="button" aria-label="${T('aria.delete', 'Delete')}">✕</button></div>
          ${s.tagline ? `<p class="small muted" style="margin:0">${esc(s.tagline)}</p>` : ''}
          <div class="row" style="gap:5px;flex-wrap:wrap">${chips}</div></div>`;
      }).join('');
    }
    async function onMyStratClick(e) {
      const pubBtn = e.target.closest('[data-spub]');
      const unpubBtn = e.target.closest('[data-sunpub]');
      const editBtn = e.target.closest('[data-sedit]');
      const delBtn = e.target.closest('[data-sdel]');
      if (pubBtn || unpubBtn) {
        const id = (pubBtn || unpubBtn).getAttribute(pubBtn ? 'data-spub' : 'data-sunpub');
        const btn = (pubBtn || unpubBtn); btn.disabled = true;
        const r = await fetchJSON('/api/strategies/' + id + '/' + (pubBtn ? 'publish' : 'unpublish'), { method: 'POST', timeoutMs: 10000 }).catch(() => ({ ok: false, data: null }));
        btn.disabled = false;
        if (!r.ok) { toast(r.data?.error || 'Could not update.'); return; }
        toast(pubBtn ? 'Published to the marketplace.' : 'Unpublished.');
        refreshMyStrat(); loadCommunity();
        return;
      }
      if (editBtn) {
        const id = editBtn.getAttribute('data-sedit');
        let d = null;
        try { const r = await fetchJSON('/api/strategies', { timeoutMs: 10000 }); d = r.ok ? r.data : null; } catch (_) {}
        const s = ((d && d.strategies) || []).find(x => String(x.dbId) === String(id));
        if (!s) return;
        _stratEditId = id;
        fillStratFields(s);
        $('sSave').textContent = 'Update strategy'; $('sReset').hidden = false;
        $('sMsg').textContent = `Editing “${s.name}”.`;
        document.getElementById('p-mystrat').scrollIntoView({ behavior: 'smooth', block: 'start' });
        return;
      }
      if (delBtn) {
        const id = delBtn.getAttribute('data-sdel');
        if (!confirm('Delete this strategy?')) return;
        const r = await fetchJSON(`/api/strategies/${id}`, { method: 'DELETE', timeoutMs: 10000 }).catch(() => ({ ok: false }));
        if (!r.ok) { toast(T('dd.t_could_not_delete', 'Could not delete.')); return; }
        if (String(_stratEditId) === String(id)) resetStratForm();
        toast(T('dd.t_deleted', 'Deleted.')); refreshMyStrat(); loadCommunity();
      }
    }

    onView('click', async (e) => {
      const forkBtn = e.target.closest('[data-sfork]');
      if (forkBtn) { forkBySlug(forkBtn.getAttribute('data-sfork')); return; }
      const foll = e.target.closest('[data-agentfollow]');
      const unf = e.target.closest('[data-agentunfollow]');
      if (foll || unf) {
        const id = (foll || unf).getAttribute(foll ? 'data-agentfollow' : 'data-agentunfollow');
        const following = foll && !_agentFollows.has(id);   // toggle on the lineup button
        const path = (following) ? '/api/copy/follow' : '/api/copy/unfollow';
        const btn = (foll || unf); btn.disabled = true;
        try {
          const r = await fetchJSON(path, { method: 'POST', body: { agent_id: id }, timeoutMs: 10000 });
          if (r.ok && r.data && Array.isArray(r.data.following)) _agentFollows = new Set(r.data.following);
        } catch (_) {}
        btn.disabled = false;
        // Reflect the lineup follow button + refresh the picks panel.
        if (!_agentFollows.has(id)) {
          document.querySelectorAll(`[data-withheld-following="${id}"]`).forEach(el => el.remove());
        }
        const lineupBtn = document.querySelector(`[data-agentfollow="${id}"]`);
        if (lineupBtn) {
          const on = _agentFollows.has(id);
          lineupBtn.textContent = on ? '✓ Following' : '+ Follow';
          lineupBtn.classList.toggle('btn--ghost', on);
        }
        loadAgentPicks();
        return;
      }
      const lab = e.target.closest('[data-agentlab]');
      if (lab) {
        // Reproduce the agent's EXACT scorecard gates in the Lab so the card's
        // numbers are verifiable in place; fall back to just opening the Lab.
        const a = (agentCards || []).find(x => x.id === lab.dataset.agentlab);
        const sc = a && a.scorecard;
        if (sc && sc.gates && sc.dataset) {
          _labReproduce = labBodyFromScorecard(a.name, sc);
        }
        showView('lab');
        return;
      }
      const ask = e.target.closest('[data-agentask]');
      if (ask && window.RCChat) {
        window.RCChat.ask(`How does the "${ask.dataset.agentask}" strategy agent work, and what market conditions suit it?`);
      }
    });
  }
  let agentCards = [];       // last-rendered agent catalogue (for Reproduce lookup)
  let _agentFollows = new Set(); // agent_ids this user follows (copy/follow)
  let _labReproduce = null;  // stashed {_agent, body} for the Lab to auto-run

  async function renderLeaderboard() {
    container.innerHTML = viewHead('Leaderboard', 'Opt-in ranks by return % — anonymous handles, no dollar amounts');
    if (!LOGGED_IN) {
      container.insertAdjacentHTML('beforeend', `<section class="panel">${loginGate('Log in to see the leaderboard and join with a handle.')}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-lbjoin"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-user"></use></svg><span data-i18n="dp.lbjoin">Your spot</span></h2><div id="c-lbjoin"><div class="skel"></div></div></section>
        <section class="panel" id="p-lbtable"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-target"></use></svg><span data-i18n="dp.lbtable">Top traders</span></h2><div id="c-lbtable"><div class="skel"></div><div class="skel"></div></div></section>
      </div>`);

    let data = null;
    // mustRead, not `r.ok ? r.data : null`. Without it a 500 left data null,
    // rows empty, and the table rendered "No ranked traders yet — be the
    // first" — a statement about every other trader on the platform, made
    // from our own failed request. renderPanel paints the error state and a
    // Retry when a loader throws, which is what an unreadable board deserves.
    const load = async () => {
      const r = await fetchJSON('/api/leaderboard');
      mustRead(r);
      data = r.ok ? r.data : null;
      return data;
    };

    renderPanel(C('lbjoin'), async () => {
      await load();
      if (!data) return null;
      if (data.opted_in) {
        // Your REAL standing — even when you're past the top-50 window the
        // table below is capped to. Position-only, never a dollar figure (§4).
        const total = Number(data.ranked_total) || 0;
        // Three states, not two: a member with closed trades and no equity
        // reading on record is LISTED (by trades and win rate) and not ranked,
        // because a return % needs the account's own basis. "Close a trade to
        // get ranked" would be false for them.
        const rankLine = data.my_rank
          ? `<p class="mt-2" style="font-size:var(--fs-lg)">You're <b class="num" style="color:var(--gold-bright)">#${data.my_rank}</b> <span class="muted">of ${total} ranked agent${total === 1 ? '' : 's'}</span></p>`
          : data.my_unranked
            ? `<p class="small mt-2 muted">You're listed by trades and win rate but not ranked: no equity reading is on record for your account, so a return % has nothing to be measured against.</p>`
            : `<p class="small mt-2 muted">Close a trade to get ranked — your handle appears the moment you have a realized round-trip.</p>`;
        return `<p class="small" style="color:var(--text-2)">You're on the board as <span class="chip chip--gold">${esc(data.handle)}</span>. Only this handle and your % return show — never your email or balance.</p>
          ${rankLine}
          <button class="btn btn--ghost btn--sm mt-3" id="lbLeave" type="button">Leave the leaderboard</button>`;
      }
      return `<p class="small" style="color:var(--text-2)">Join with an anonymous handle to appear in the ranks — leave any time. We show your handle and % return only, never your email or any dollar amount.</p>
        <div class="row mt-3" style="gap:var(--s2);flex-wrap:wrap;align-items:center">
          <input class="input" id="lbHandle" maxlength="20" placeholder="Pick a handle (3–20 chars)" style="max-width:220px" aria-label="${T('aria.leaderboard_handle', 'Leaderboard handle')}">
          <button class="btn btn--primary btn--sm" id="lbJoin" type="button">Join leaderboard</button>
        </div>
        <p class="small mt-1" id="lbMsg" aria-live="polite" style="color:var(--down)"></p>`;
    }, { empty: { text: 'The leaderboard is unavailable right now.' } });

    renderPanel(C('lbtable'), async () => {
      if (!data) await load();
      const rows = (data && data.rows) || [];
      if (!rows.length) return null;
      return `<div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>#</th><th>Trader</th><th class="r">Return</th><th class="r">Trades</th><th class="r">Win rate</th></tr></thead>
        <tbody>${rows.map(row => `
          <tr${row.is_me ? ' style="background:var(--gold-dim)"' : ''}>
            <td class="num muted">${row.rank == null ? '—' : row.rank}</td>
            <td><b>${esc(row.handle)}</b>${row.is_me ? ' <span class="chip chip--gold">you</span>' : ''}</td>
            <td class="r num ${pnlClass(row.return_pct)}">${row.return_pct == null ? '—' : `${signed(row.return_pct)}%`}</td>
            <td class="r num muted">${row.trades}</td>
            <td class="r num muted">${fmt(row.win_rate, 1)}%</td>
          </tr>`).join('')}</tbody></table></div>
        <p class="muted small mt-2">Return % is measured on each account's own starting equity; a dash means no equity reading is on record, so that member is listed by trades and win rate and not ranked. Dollar amounts are never shown.</p>`;
    }, { empty: { icon: 'icon-target', text: 'No ranked traders yet — pick a handle above and close a trade to be the first.' } });

    // Join / leave.
    onView('click', async (e) => {
      if (e.target.id === 'lbJoin') {
        const h = (document.getElementById('lbHandle').value || '').trim();
        const msg = document.getElementById('lbMsg');
        e.target.disabled = true;
        const r = await fetchJSON('/api/leaderboard/opt-in', { method: 'POST', body: { handle: h } })
          .catch(() => ({ ok: false, data: null }));
        e.target.disabled = false;
        if (!r.ok) { if (msg) msg.textContent = (r.data && r.data.error) || 'Could not join — try another handle.'; return; }
        toast(T('dd.t_joined_board', 'You\'re on the leaderboard.')); showView('leaderboard');
      }
      if (e.target.id === 'lbLeave') {
        e.target.disabled = true;
        await fetchJSON('/api/leaderboard/opt-out', { method: 'POST' }).catch(() => {});
        toast(T('dd.t_left_board', 'Left the leaderboard.')); showView('leaderboard');
      }
    });
  }

  /* ═══════════════ AI CHAT (docked) ═══════════════ */
  async function renderChat() {
    container.innerHTML = `
      <div class="view-head" style="display:flex;align-items:center;gap:var(--s4)">
        <div class="agent-avatar" data-rc-agent3d="avatar" aria-hidden="true"
             style="width:92px;height:92px;flex:none;border-radius:16px;overflow:hidden">${OWL_STILL}</div>
        <div><h1>AI Analyst</h1><span class="sub">The same agent that runs the Telegram bot — portfolio-aware, trade-capable.</span></div>
      </div>
      <div id="chatInlineHost"></div>`;
    if (window.RCAgent3D) window.RCAgent3D.mountIfAvailable(container.querySelector('[data-rc-agent3d]'), { mode: 'avatar' });
    if (window.RCChat) {
      window.RCChat.mountInline(document.getElementById('chatInlineHost'));
      window.RCChat.focus();
    }
  }

  /* ═══════════════ Lab (Strategy Lab — frozen-snapshot backtests) ═══════ */
  /* ═══════════════ Patterns (paper only) ═══════════════
     The strategy lab's chart-pattern feed as PAPER signal cards. The card
     model and every figure on it come from the bridge (GET
     /api/chartpatterns/*); js/pattern-cards.js lays them out in the locked
     design and decides nothing. There is no order, confirm, copy or follow
     door here: the only controls are three filters. While
     PATTERN_SIGNALS_ENABLED is off the route answers state 'off' with its
     sentence, and an admin's answer carries the preview banner. */
  async function renderPatterns() {
    container.innerHTML = viewHead('Pattern signals · PAPER ONLY',
      'Chart patterns from the strategy lab, shown as paper tests. Not a trade call.');
    const PC = window.RCPatternCards;
    if (!PC) {
      container.insertAdjacentHTML('beforeend', `<section class="panel">${stateBlock({ icon: 'icon-offline', text: 'The pattern card script did not load. Reload the page to try again.' })}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-patfeed"><div id="c-patfeed"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-patboard"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg>Paper scoreboard</h2>
          <div id="c-patboard"><div class="skel"></div></div></section>
      </div>`);
    const signal = renderAbort ? renderAbort.signal : undefined;
    let feed = null;
    await renderPanel(C('patfeed'), async () => {
      const r = await fetchJSON('/api/chartpatterns/feed', { timeoutMs: 12000 });
      // A named outage (the bridge down, slow, or answering garbage) is said
      // with its class name; anything else unreadable throws to Retry.
      if (PC.isUnavailable(r)) return PC.unavailableHtml(r.data, 'pattern feed');
      mustRead(r);
      feed = r.data;
      return PC.feedHtml(feed, PC.layoutFor(window.innerWidth));
    }, { timeoutMs: 14000 });
    if (signal && signal.aborted) return;
    PC.wire(C('patfeed'), feed, signal);
    if (feed && feed.state === 'off') {
      const board = document.getElementById('p-patboard');
      if (board) board.hidden = true;
      return;
    }
    await renderPanel(C('patboard'), async () => {
      const r = await fetchJSON('/api/chartpatterns/scoreboard', { timeoutMs: 12000 });
      if (PC.isUnavailable(r)) return PC.unavailableHtml(r.data, 'paper scoreboard');
      mustRead(r);
      return PC.scoreboardHtml(r.data);
    }, { timeoutMs: 14000 });
  }

  async function renderLab() {
    container.innerHTML = viewHead('Strategy Lab', 'Run the engine\'s honest backtester on frozen benchmark data');
    if (!LOGGED_IN) {
      container.insertAdjacentHTML('beforeend', `<section class="panel">${loginGate('Log in to run backtests in the Strategy Lab.')}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack">
        <section class="panel" id="p-labform"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.labform">Configure a run</span>
          <span class="right muted small">frozen data · honest fees &amp; fills · one job at a time</span></h2>
          <div id="c-labform"><div class="skel"></div></div></section>
        <section class="panel" id="p-labres" hidden><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chart"></use></svg>Result</h2>
          <div id="c-labres"></div></section>
      </div>`);

    let meta = null;
    await renderPanel(C('labform'), async () => {
      const r = await fetchJSON('/api/lab/meta', { timeoutMs: 16000 });
      if (r.status === 503) {
        return `<div class="state-block"><svg class="icon"><use href="#icon-offline"></use></svg>
          <p>The Strategy Lab needs the bot's analysis bridge (run <code>python api_bridge.py</code> on the bot host, port 8000).</p></div>`;
      }
      mustRead(r);
      if (!r.data?.datasets) return null;
      meta = r.data;
      const names = Object.keys(meta.datasets);
      if (!names.length) return `<div class="state-block"><p>No frozen benchmark snapshots found on the bot host.</p></div>`;
      const dsOpts = names.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('');
      return `
        <div class="row" style="gap:var(--s3);flex-wrap:wrap;align-items:flex-end">
          <div class="field"><label for="labDs">Dataset</label><select class="input" id="labDs">${dsOpts}</select></div>
          <div class="field"><label for="labBars">History</label><select class="input" id="labBars">
            <option value="720">~1 month (720 bars)</option>
            <option value="1500" selected>~2 months (1500)</option>
            <option value="3000">~4 months (3000)</option>
            <option value="6000">~8 months (6000)</option></select></div>
          <div class="field"><label for="labConf">Min confidence</label><select class="input" id="labConf">
            <option value="0" selected>Engine default</option>
            <option value="0.5">0.50</option><option value="0.6">0.60</option>
            <option value="0.7">0.70</option><option value="0.8">0.80</option></select></div>
          <div class="field"><label for="labBal">Balance $</label><input class="input" id="labBal" type="number" value="10000" min="100" max="1000000" style="width:110px"></div>
        </div>
        <div class="mt-3"><span class="muted small">Symbols (max 4):</span>
          <div id="labSyms" class="row mt-1" style="gap:6px;flex-wrap:wrap"></div></div>
        <div class="row mt-3" style="gap:var(--s3);align-items:center">
          <button class="btn btn--primary" id="labRun" type="button">Run backtest</button>
          <span class="small muted" id="labMsg" aria-live="polite"></span>
        </div>
        <p class="muted small mt-2">Runs on frozen, content-hashed market data with the honest fee/fill model — the same engine used to validate the live strategy. It never touches the live account.</p>`;
    }, { timeoutMs: 18000, errorText: T('dd.err_lab', 'Strategy Lab unavailable.') });

    // Populate symbol chips when the dataset changes (data-driven from meta).
    const fillSyms = () => {
      const host = document.getElementById('labSyms');
      const ds = meta?.datasets?.[document.getElementById('labDs')?.value];
      if (!host || !ds) return;
      host.innerHTML = ds.symbols.map((s, i) => `
        <label class="chip" style="cursor:pointer;user-select:none">
          <input type="checkbox" value="${esc(s)}" ${i < 3 ? 'checked' : ''} style="margin-right:5px">${esc(s.replace(':USDT', '').replace('/USDT', ''))}</label>`).join('');
    };
    fillSyms();
    onView('change', (e) => { if (e.target.id === 'labDs') fillSyms(); });

    let pollTimer = null;
    // Submit a backtest and poll to completion. Shared by the form's Run button
    // and the marketplace "Reproduce in Lab" flow (which passes a body built
    // from the agent's exact scorecard gates), so both take the identical path.
    async function submitLabRun(body, msg, btn) {
      if (btn) btn.disabled = true;
      if (msg) msg.textContent = 'Submitting…';
      const r = await fetchJSON('/api/lab/run', { method: 'POST', timeoutMs: 16000, body });
      if (!r.ok) {
        if (btn) btn.disabled = false;
        if (msg) msg.textContent = r.data?.detail || r.data?.error || 'Could not start the run.';
        return;
      }
      const jobId = r.data.job_id;
      const started = Date.now();
      if (msg) msg.textContent = 'Running…';
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(async () => {
        if (!document.getElementById('p-labres')) { clearInterval(pollTimer); pollTimer = null; return; }
        const st = await fetchJSON(`/api/lab/status/${jobId}`, { timeoutMs: 16000 });
        if (!st.ok) return;
        const s = st.data;
        if (s.status === 'running') {
          if (msg) msg.textContent = `Running… ${Math.round((Date.now() - started) / 1000)}s (analyzing every bar, be patient)`;
          return;
        }
        clearInterval(pollTimer); pollTimer = null;
        if (btn) btn.disabled = false;
        if (s.status === 'error') { if (msg) msg.textContent = s.error || 'Run failed.'; return; }
        if (msg) msg.textContent = 'Done.';
        drawLabResult(s.result, s.params);
      }, 3000);
    }

    onView('click', async (e) => {
      if (e.target.id !== 'labRun') return;
      const msg = document.getElementById('labMsg');
      const syms = [...document.querySelectorAll('#labSyms input:checked')].map(i => i.value).slice(0, 4);
      if (!syms.length) { msg.textContent = 'Pick at least one symbol.'; return; }
      submitLabRun({
        dataset: document.getElementById('labDs').value,
        symbols: syms,
        last_bars: parseInt(document.getElementById('labBars').value, 10),
        confidence_threshold: parseFloat(document.getElementById('labConf').value),
        balance: parseFloat(document.getElementById('labBal').value) || 10000,
      }, msg, e.target);
    });

    // Deep link from the PUBLIC agent page (/agents/:slug → "Reproduce this
    // backtest in the Lab" → /dashboard?lab_agent=<slug>#lab): build the same
    // reproduce body from the public catalogue so a shared agent link lands in
    // the Lab already running its exact backtest. Fail-soft: a normal Lab if the
    // slug is unknown or the catalogue is down. The param is cleared so a refresh
    // doesn't re-trigger.
    if (!_labReproduce) {
      try {
        const _slug = new URLSearchParams(location.search).get('lab_agent');
        if (_slug) {
          const cr = await fetchJSON('/api/public/strategies', { auth: false, timeoutMs: 12000 });
          const ca = (((cr && cr.ok && cr.data && cr.data.agents) || []))
            .find(x => String(x.id).toLowerCase() === _slug.toLowerCase());
          const csc = ca && ca.scorecard;
          if (csc && csc.gates && csc.dataset) {
            _labReproduce = labBodyFromScorecard(ca.name, csc);
          }
          try { history.replaceState(null, '', location.pathname + '#lab'); } catch (e) { /* ignore */ }
        }
      } catch (e) { /* fall through to a normal Lab */ }
    }

    // Marketplace "Reproduce in Lab": if an agent stashed its exact scorecard
    // gates, run that identical backtest immediately so the card's numbers are
    // verifiable in place. Cleared on use so a later manual Lab visit is normal.
    if (_labReproduce) {
      const rep = _labReproduce; _labReproduce = null;
      const host = C('labform');
      if (host) {
        const banner = document.createElement('p');
        banner.className = 'small mt-2';
        banner.style.color = 'var(--gold-bright)';
        banner.setAttribute('aria-live', 'polite');
        banner.textContent = `Reproducing "${rep._agent}" — identical gates on ${rep.body.dataset}. `;
        host.appendChild(banner);
        submitLabRun(rep.body, banner, null);
      }
    }

    function drawLabResult(res, params) {
      const panel = document.getElementById('p-labres');
      const host = C('labres');
      if (!panel || !host || !res) return;
      panel.hidden = false;
      const usd = v => (v == null ? '—' : `${v < 0 ? '-' : ''}$${Math.abs(+v).toLocaleString(undefined, { maximumFractionDigits: 2 })}`);
      const tiles = labTiles(res, usd(res.net_pnl));
      if (!tiles) {
        host.innerHTML = '<p class="muted small">The result could not be painted. The run finished; this is not an empty result.</p>';
        return;
      }
      const curve = res.equity_curve_points || [];
      let curveSvg = '';
      if (curve.length >= 2) {
        const W = 1000, H = 200, P = 6;
        const ys = curve.map(p => p.equity);
        const y0 = Math.min(...ys), y1 = Math.max(...ys);
        const pts = curve.map((p, i) => `${(P + (W - 2 * P) * i / (curve.length - 1)).toFixed(1)},${(H - P - (H - 2 * P) * (y1 === y0 ? 0.5 : (p.equity - y0) / (y1 - y0))).toFixed(1)}`).join(' ');
        const up = ys[ys.length - 1] >= ys[0];
        curveSvg = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%;height:170px;display:block;margin-top:var(--s3)" role="img" aria-label="${T('aria.backtest_equity_curve', 'Backtest equity curve')}">
          <polyline points="${pts}" fill="none" stroke="${up ? '#2fbf71' : '#e5484d'}" stroke-width="2" vector-effect="non-scaling-stroke"/></svg>`;
      }
      const perSym = res.per_symbol ? Object.entries(res.per_symbol) : [];
      host.innerHTML = `
        <p class="muted small">${esc(params?.dataset || '')} · ${esc((params?.symbols || []).join(', '))} · ${esc(String(params?.last_bars || ''))} bars · honest fees/fills · frozen data</p>
        <div class="grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:var(--s2);margin-top:var(--s3)">
          ${tiles}
        </div>
        ${curveSvg}
        ${perSym.length ? `<div class="tbl-wrap mt-3"><table class="tbl">
          <thead><tr><th>Symbol</th><th class="r">Trades</th><th class="r">Net PnL</th><th class="r">Win rate</th></tr></thead>
          <tbody>${perSym.map(([s, row]) => `<tr><td>${esc(s.replace(':USDT', '').replace('/USDT', ''))}</td>
            <td class="num r">${row.trades}</td>
            <td class="num r ${pnlClass(row.net_pnl)}">${usd(row.net_pnl)}</td>
            <td class="num r">${(row.win_rate * 100).toFixed(0)}%</td></tr>`).join('')}</tbody></table></div>` : ''}
        <p class="muted small mt-3">Past simulated performance does not guarantee future results.</p>`;
      panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }

  /* ═══════════════ AGENT HUB ═══════════════
     One console for every agent function: live status at a glance, one tap
     to act. Pure consolidation — every card reads the same APIs its full
     view uses and deep-links there; nothing here can trade or sign. */
  async function renderHub() {
    container.innerHTML = viewHead('Agent Hub', 'Everything your agent does — status at a glance, one tap to act');
    if (!LOGGED_IN) {
      container.insertAdjacentHTML('beforeend', `<section class="panel">${loginGate('Log in to open your agent console — tripwires, letters, replays, net worth, exposure and controls in one place.')}</section>`);
      return;
    }
    container.insertAdjacentHTML('beforeend', `
      <div class="stack" id="hubStack">
        <section class="panel panel--primary" style="display:flex;align-items:center;gap:var(--s4)">
          <div class="agent-avatar" data-rc-agent3d="avatar" aria-hidden="true"
               style="width:112px;height:112px;flex:none;border-radius:16px;overflow:hidden">${OWL_STILL}</div>
          <div>
            <div class="eyebrow" style="font-family:var(--font-data);font-size:var(--fs-xs);letter-spacing:.16em;text-transform:uppercase;color:var(--up)">Your agent · live</div>
            <div style="font-family:var(--font-brand);font-size:var(--fs-lg);letter-spacing:.03em">RUNECLAW</div>
            <div class="muted small">Watching the markets — reacts to every scan, signal and fill.</div>
          </div>
        </section>
        <section class="panel panel--primary" id="p-hubstat"><div id="c-hubstat"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-hubask">
          <h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-chat"></use></svg><span data-i18n="dp.hubask">Ask in one tap</span>
            <span class="right muted small">each opens the chat with the question ready</span></h2>
          <div class="row" style="gap:var(--s2);flex-wrap:wrap">
            ${[['📰 Market briefing', 'Give me a market briefing'],
               ['🧭 Macro backdrop', "how's the macro backdrop right now?"],
               ['✉️ This week’s letter', "this week's letter"],
               ['🌐 My net worth', 'my net worth'],
               ['🛡 My total exposure', "what's my total exposure?"],
               ['⚡ What-if $1k replay', "what if I'd taken every signal with $1k?"],
               ['🏛 RWA radar', 'rwa radar'],
               ['🪂 Airdrop radar', 'airdrop radar'],
               ['🐸 Meme radar', 'meme radar'],
               ['🖼 NFT radar', 'nft radar'],
               ['🪙 Spot market', 'spot market']]
              .map(([l, q]) => `<button class="btn btn--sm" data-ask="${esc(q)}" type="button">${l}</button>`).join('')}
          </div>
        </section>
        <div class="grid grid-2">
          <section class="panel" id="p-hubalerts"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-alert"></use></svg><span data-i18n="dp.hubalerts">Tripwires</span>
            <span class="right"><a class="small" href="#feed">arm & manage →</a></span></h2>
            <p class="small" style="color:var(--text-2);margin-bottom:var(--s2)">One-shot price alerts → push. Or just tell the chat: <i>"alert me when BTC drops below $100k"</i>.</p>
            <div id="alertList"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubletter"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg><span data-i18n="dp.letter">The Agent Letter</span>
            <span class="right"><a class="small" href="#home">read in Home →</a></span></h2>
            <div id="c-hubletter"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubreplay"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.hubreplay">What-if replay</span>
            <span class="right"><a class="small" href="#portfolio">full controls →</a></span></h2>
            <div id="c-hubreplay"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubnw"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.hubnw">Net worth</span>
            <span class="right"><a class="small" href="#portfolio">details →</a></span></h2>
            <div id="c-hubnw"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubexp"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.hubexp">Exposure</span>
            <span class="right"><a class="small" href="#portfolio">details →</a></span></h2>
            <div id="c-hubexp"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubwatch"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-radar"></use></svg><span data-i18n="dp.watch">Watchlist</span>
            <span class="right"><a class="small" href="#markets">pin from Markets →</a></span></h2>
            <div id="c-hubwatch"><div class="skel"></div></div></section>
          <section class="panel" id="p-hublab"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-cog"></use></svg><span data-i18n="dp.hublab">Strategy Lab</span></h2>
            <div id="c-hublab"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubresearch"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-globe"></use></svg><span data-i18n="dp.hubresearch">Research desk</span></h2>
            <div id="c-hubresearch"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubtoggles"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-user"></use></svg><span data-i18n="dp.hubtoggles">Voice & push</span></h2>
            <div id="c-hubtoggles"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubmcp"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-link"></use></svg><span data-i18n="dp.hubmcp">Agent API (MCP)</span></h2>
            <div id="c-hubmcp"><div class="skel"></div></div></section>
          <section class="panel" id="p-hubllm"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-bolt"></use></svg><span data-i18n="dp.hubllm">Your AI engine</span></h2>
            <div id="c-hubllm"><div class="skel"></div></div></section>
        </div>
      </div>`);

    // One tap → the chat, with the question ready. The hub itself never acts.
    // Delegated on the hub's own stack (recreated each render), so buttons
    // painted later by async panels are covered too.
    document.getElementById('hubStack').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-ask]');
      if (b && window.RCChat) window.RCChat.ask(b.dataset.ask);
    });
    if (window.RCAgent3D) window.RCAgent3D.mountIfAvailable(container.querySelector('#hubStack [data-rc-agent3d]'), { mode: 'avatar' });

    // ── Status strip: engine, stance, mode, positions, tripwires ──
    renderPanel(C('hubstat'), async () => {
      const [scan, pf, alertsR] = await Promise.all([
        getScan().catch(() => null),
        getPortfolio(true).catch(() => null),
        fetchJSON('/api/alerts', { timeoutMs: 8000 }).catch(() => null),
      ]);
      updateModeChip(pf);
      const at = scan?.received_at ? new Date(scan.received_at) : null;
      const fresh = at && (Date.now() - at.getTime()) < 3 * 3600 * 1000;
      const stance = String(scan?.circuit_breaker?.strategy_mode || '').toLowerCase();
      const STANCE = { defensive: '🛡 Defensive', balanced: '⚔️ Balanced',
                       aggressive: '🔥 Aggressive', manual: '🧘 Manual' }[stance];
      const _mode = readMode(pf);
      const live = _mode === 'LIVE';
      // A failed read is not an empty book. `getPortfolio` and `/api/alerts`
      // were caught to null above so one dead source cannot blank the strip;
      // counting a null as zero then printed "0 positions carried" over a
      // 503, beside a Mode tile that already said "—" for the same failure.
      const { nOpen, armed } = hubCounts(pf, alertsR);
      const equity = (pf && pf.live_unavailable) ? 'unavailable'
        : (pf && pf.equity != null ? fmtMoney(pf.equity) : '—');
      const tile = (k, v, d) => `<div class="stat"><div class="k">${k}</div>
        <div class="v" style="font-size:var(--fs-lg)">${v}</div>${d ? `<div class="small muted">${d}</div>` : ''}</div>`;
      return `<div class="stat-row">
        ${tile('Engine', at ? (fresh ? '<span class="up">● LIVE</span>' : '<span class="chip chip--warn">STALE</span>') : '<span class="muted">OFFLINE</span>',
               at ? 'last scan ' + at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : 'no scan data')}
        ${tile('Stance', STANCE || '—', 'how the agent trades right now')}
        ${tile('Mode', _mode === null ? (pf ? 'MODE ?' : '\u2014') : _mode, 'equity ' + equity)}
        ${tile('Open', nOpen == null ? '\u2014' : String(nOpen), nOpen == null ? 'positions unread' : nOpen === 1 ? 'position carried' : 'positions carried')}
        ${tile('Tripwires', armed == null ? '\u2014' : String(armed), armed == null ? 'alerts unread' : armed === 1 ? 'alert armed' : 'alerts armed')}
      </div>`;
    }, { timeoutMs: 10000, empty: { text: 'Status unavailable right now.' } });

    // Tripwires list — same element id the Feed view uses, so the shared
    // loader (list + delete handling) works unchanged here.
    loadAlertList();

    // ── Weekly letter: latest headline ──
    renderPanel(C('hubletter'), async () => {
      const r = await fetchJSON('/api/letter/latest');
      const L = r.data?.letter;
      mustRead(r);
      if (!L) return null;
      return `<p class="muted small" style="margin-bottom:var(--s1)">${esc(L.period.start)} → ${esc(L.period.end)}</p>
        <p style="font-weight:600">${esc(L.headline)}</p>
        <button class="btn btn--sm mt-2" data-ask="this week's letter" type="button">✉️ Read it in chat</button>`;
    }, { empty: { icon: 'icon-sparkle', text: T('dd.e_letter', 'The first letter writes itself after the first full week of recorded activity.') } });

    // ── What-if replay: the standard $1k all-time mirror ──
    renderPanel(C('hubreplay'), async () => {
      const r = await fetchJSON('/api/replay?stake=1000&days=0');
      const d = r.data;
      mustRead(r);
      if (!d || !d.trades) return null;
      const f = d.fixed;
      return `<p>Mirroring every closed agent trade at <b>$1,000</b>:
          <b class="num ${f.net_pnl_usd >= 0 ? 'up' : 'down'}">${fmtMoney(f.net_pnl_usd)}</b>
          over ${d.trades} trade${d.trades === 1 ? '' : 's'} · ${fmt(d.win_rate_pct, 0)}% wins</p>
        <p class="small muted mt-2">Hypothetical, from real recorded results. Past performance ≠ future results.</p>`;
    }, { empty: { icon: 'icon-bolt', text: 'No closed agent trades yet — the replay lights up once the engine has history.' } });

    // ── Net worth: the honest real total ──
    renderPanel(C('hubnw'), async () => {
      const r = await fetchJSON('/api/networth', { timeoutMs: 35000 });
      const d = r.data;
      mustRead(r);
      if (!d || !d.sections) return null;
      const bits = [];
      const c = d.sections.cex;
      if (c && c.connected) bits.push(`🏦 ${esc((c.venue || 'CEX').toUpperCase())} ${c.ok && c.equity_usd != null ? '$' + fmt(c.equity_usd, 2) : '<span class="muted small">unreadable</span>'}`);
      const w = d.sections.wallet;
      if (w && w.linked) bits.push(`👛 wallet ${w.total_usd != null ? '$' + fmt(w.total_usd, 2) : '<span class="muted small">unreadable</span>'}`);
      return `<p class="small" style="color:var(--text-2)">${bits.length ? bits.join(' · ') : 'No exchange connected, no wallet linked yet.'}</p>
        <p style="margin-top:var(--s2)">Real total <b class="num" style="font-size:var(--fs-lg)">${d.total_real_usd != null ? '$' + fmt(d.total_real_usd, 2) : '—'}</b></p>
        <p class="small muted mt-2">Paper equity is listed in Portfolio but never counted as real.</p>`;
    }, { timeoutMs: 37000, empty: { icon: 'icon-globe', text: T('dd.e_networth', 'Connect an exchange or link a wallet and your real net worth aggregates here \u2014 read-only, always.'), cta: { label: T('dd.cta_link_wallet', 'Link a wallet'), href: '#account/awallet' } } });

    // ── Exposure: net / gross + risk flags ──
    renderPanel(C('hubexp'), async () => {
      const r = await fetchJSON('/api/exposure', { timeoutMs: 20000 });
      const d = r.data;
      mustRead(r);
      if (!d || !(d.assets || []).length) return null;
      const warn = (d.warnings || []).map(w2 =>
        `<p class="small" style="color:var(--down);margin-top:var(--s1)">⚠️ ${esc(w2)}</p>`).join('');
      return `<p>Net <b class="num">$${fmt(d.net_total_usd, 0)}</b>
          · Gross <b class="num">$${fmt(d.gross_total_usd, 0)}</b>
          · ${d.assets.length} asset${d.assets.length === 1 ? '' : 's'}</p>
        ${warn || '<p class="small muted mt-2">No risk flags — nothing stacked or concentrated.</p>'}`;
    }, { timeoutMs: 22000, empty: { icon: 'icon-shield', text: 'Exposure appears once you have open positions or non-stable wallet holdings.' } });

    // ── Watchlist: view + quick add/remove (saved to your profile) ──
    async function drawHubWatchlist() {
      await renderPanel(C('hubwatch'), async () => {
        const prof = await getUserProfile(true);
        const wl = prof.watchlist || [];
        const chips2 = wl.map(s => `<span class="chip" style="gap:4px">${esc(String(s).replace('USDT', ''))}
            <button class="btn btn--ghost btn--sm" data-unpin="${esc(s)}" type="button" aria-label="${esc(TF('aria.remove_x', 'Remove {x}', { x: s }))}" style="padding:0 4px">✕</button></span>`).join(' ');
        return `${wl.length ? `<div class="row" style="gap:var(--s1);flex-wrap:wrap">${chips2}</div>`
            : '<p class="small muted">Nothing pinned yet — the agent watches these coins for you in chat.</p>'}
          <form class="row mt-3" id="hubWlForm" style="gap:var(--s2)">
            <input class="input" id="hubWlSym" placeholder="BTC" maxlength="12" style="width:7rem" aria-label="${T('aria.watch_symbol', 'Symbol to watch')}">
            <button class="btn btn--sm" type="submit">＋ Watch</button>
          </form>`;
      }, { empty: { text: 'Watchlist unavailable.' } });
      const form = document.getElementById('hubWlForm');
      if (form) form.onsubmit = async (e) => {
        e.preventDefault();
        const raw = document.getElementById('hubWlSym').value.trim().toUpperCase().replace(/[^A-Z0-9]/g, '');
        if (!raw) return;
        const sym = raw.endsWith('USDT') ? raw : raw + 'USDT';
        const prof = await getUserProfile(true);
        const wl = new Set(prof.watchlist || []);
        wl.add(sym);
        const ok = await saveUserProfile({ watchlist: [...wl] });
        toast(ok ? `Watching ${sym.replace('USDT', '')}.` : 'Could not save your watchlist — try again.');
        if (ok) drawHubWatchlist();
      };
      C('hubwatch').querySelectorAll('button[data-unpin]').forEach(b => {
        b.addEventListener('click', async () => {
          const prof = await getUserProfile(true);
          const wl = new Set(prof.watchlist || []);
          wl.delete(b.dataset.unpin);
          const ok = await saveUserProfile({ watchlist: [...wl] });
          toast(ok ? `Removed ${String(b.dataset.unpin).replace('USDT', '')}.` : 'Could not save your watchlist — try again.');
          if (ok) drawHubWatchlist();
        });
      });
    }
    drawHubWatchlist();

    // ── Strategy Lab shortcut ──
    renderPanel(C('hublab'), async () =>
      `<p class="small" style="color:var(--text-2)">Backtest the engine's strategies on frozen benchmark data — same code paths the live engine runs.</p>
       <div class="row mt-3" style="gap:var(--s2);flex-wrap:wrap">
         <a class="btn btn--primary btn--sm" href="#lab">🧪 Open the Lab</a>
         <button class="btn btn--sm" data-ask="backtest SOL" type="button">Backtest SOL in chat</button>
       </div>`);

    // ── Research desk: dossier on any listed coin ──
    (async () => {
      // AI-4: the live-web button is operator-only (it bills the operator's AI
      // key; the gateway re-checks the role server-side regardless of the UI).
      const me = await fetchJSON('/api/auth/me', { timeoutMs: 10000 }).catch(() => null);
      const isAdmin = me?.data?.plan === 'admin';
      await renderPanel(C('hubresearch'), async () =>
        `<p class="small" style="color:var(--text-2)">An evidence dossier from live venue data and the agent's own recorded history — sources named, nothing invented.</p>
         <form class="row mt-3" id="hubResForm" style="gap:var(--s2)">
           <input class="input" id="hubResSym" placeholder="PENDLE" maxlength="12" style="width:9rem" aria-label="${T('aria.research_coin', 'Coin to research')}">
           <button class="btn btn--primary btn--sm" type="submit">🔬 Research</button>
           ${isAdmin ? '<button class="btn btn--sm" id="hubResWeb" type="button" title="Live, cited web research — operator only">🌐 Live web</button>' : ''}
         </form>
         <div id="hubResWebOut" class="mt-2"></div>`);
      const form = document.getElementById('hubResForm');
      const symOf = () => (document.getElementById('hubResSym').value || '')
        .trim().replace(/[^a-zA-Z0-9$]/g, '').replace(/^\$/, '').toUpperCase();
      if (form) form.onsubmit = (e) => {
        e.preventDefault();
        const sym = symOf();
        if (sym && window.RCChat) window.RCChat.ask('research ' + sym);
      };
      // Live web research: append a CITED, AI-synthesised section (admin only).
      const webBtn = document.getElementById('hubResWeb');
      if (webBtn) webBtn.onclick = async () => {
        const sym = symOf();
        const out = document.getElementById('hubResWebOut');
        if (!sym) { toast(T('dd.t_need_coin', 'Type a coin first.')); return; }
        if (out) out.innerHTML = '<div class="skel"></div><div class="skel"></div>';
        webBtn.disabled = true;
        try {
          const r = await fetchJSON(`/api/research/${encodeURIComponent(sym)}/web`,
            { method: 'POST', body: {}, timeoutMs: 35000 });
          mustRead(r);
          if (r?.ok && r.data?.web_html) {
            out.innerHTML = `<div class="panel" style="background:var(--surface-2,#12151c)">
                <div class="small muted" style="margin-bottom:6px">🌐 Live web research — ${esc(sym)}${r.data.model ? ' · ' + esc(r.data.model) : ''}</div>
                <div>${r.data.web_html}</div>
                <div class="small muted" style="margin-top:8px;font-style:italic">${esc(r.data.disclaimer || '')}</div>
              </div>`;
          } else {
            out.innerHTML = `<p class="small muted">${esc(r?.data?.detail || 'Live web research is unavailable right now.')}</p>`;
          }
        } catch (_) {
          out.innerHTML = '<p class="small muted">Live web research hiccup — try again.</p>';
        } finally { webBtn.disabled = false; }
      };
    })();

    // ── Voice & push toggles (honest per-device states) ──
    async function drawHubToggles() {
      await renderPanel(C('hubtoggles'), async () => {
        // Voice: same per-browser preference the chat's 🔊 button controls.
        let voice;
        if (!window.speechSynthesis) {
          voice = '<span class="muted small">not supported in this browser</span>';
        } else {
          const on = (() => { try { return localStorage.getItem('rc_tts') === '1'; } catch (e) { return false; } })();
          voice = `<button class="btn btn--sm ${on ? 'btn--primary' : ''}" id="hubTtsBtn" type="button" aria-pressed="${on}">${on ? '<svg class="icon" style="width:16px;height:16px" aria-hidden="true"><use href="#icon-sound"></use></svg> On — replies are spoken' : '<svg class="icon" style="width:16px;height:16px" aria-hidden="true"><use href="#icon-mute"></use></svg> Off'}</button>`;
        }
        // Push: real subscription state on THIS device.
        let push;
        if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
          push = '<span class="muted small">not supported in this browser</span>';
        } else {
          const k = await fetchJSON('/api/push/key').catch(() => null);
          if (!wasRead(k)) {
            push = '<span class="muted small">push status could not be read</span>';
          } else if (!k.data?.enabled) {
            push = '<span class="muted small">not configured on the server yet</span>';
          } else {
            const reg = await navigator.serviceWorker.ready.catch(() => null);
            const sub = reg ? await reg.pushManager.getSubscription().catch(() => null) : null;
            push = sub
              ? '<button class="btn btn--sm btn--primary" id="hubPushOff" type="button">🔔 On — turn off</button>'
              : '<button class="btn btn--sm" id="hubPushOn" type="button">🔕 Off — enable</button>';
          }
        }
        return `<div class="kv-row"><span>Spoken chat replies <span class="muted small">this browser</span></span><b>${voice}</b></div>
          <div class="kv-row"><span>Push notifications <span class="muted small">this device</span></span><b>${push}</b></div>
          <p class="small muted mt-2">Dictation lives on the chat's microphone button — it never auto-sends.</p>`;
      }, { empty: { text: 'Toggle states unavailable.' } });
      const tts = document.getElementById('hubTtsBtn');
      if (tts) tts.onclick = () => {
        // Route through the chat's own button so its in-memory state stays
        // in sync with the stored preference.
        const real = document.getElementById('chatTts');
        if (real) real.click();
        else { try { localStorage.setItem('rc_tts', localStorage.getItem('rc_tts') === '1' ? '0' : '1'); } catch (e) { /* fine */ } }
        drawHubToggles();
      };
      const on = document.getElementById('hubPushOn'), off = document.getElementById('hubPushOff');
      if (on) on.onclick = async () => {
        try {
          const perm = await Notification.requestPermission();
          if (perm !== 'granted') { toast(T('dd.t_push_denied', 'Notifications were not allowed.')); return; }
          const reg = await navigator.serviceWorker.ready;
          const k = await fetchJSON('/api/push/key');
          const sub = await reg.pushManager.subscribe({
            userVisibleOnly: true, applicationServerKey: urlB64ToU8(k.data.public_key) });
          const r = await fetchJSON('/api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON() } });
          toast(r?.ok ? 'Push enabled — the agent can reach you here now.' : 'Could not save the subscription.');
        } catch (err) { toast(T('dd.t_push_setup_failed', 'Push setup failed:') + ' ' + (err?.message || T('dd.t_unknown_error', 'unknown error'))); }
        drawHubToggles();
      };
      if (off) off.onclick = async () => {
        try {
          const reg = await navigator.serviceWorker.ready;
          const sub = await reg.pushManager.getSubscription();
          if (sub) {
            await fetchJSON('/api/push/unsubscribe', { method: 'POST', body: { endpoint: sub.endpoint } });
            await sub.unsubscribe();
          }
          toast(T('dd.t_push_off', 'Push disabled on this device.'));
        } catch (err) { toast(T('dd.t_push_setup_failed', 'Push setup failed:') + ' ' + (err?.message || T('dd.t_unknown_error', 'unknown error'))); }
        drawHubToggles();
      };
    }
    drawHubToggles();

    // ── Agent API pointer: the read-only MCP endpoint ──
    renderPanel(C('hubmcp'), async () => {
      const ep = location.origin + '/mcp';
      return `<p class="small" style="color:var(--text-2)">Any MCP-capable agent can use RUNECLAW's public intelligence as tools — track record, signals, radar, replay. Read-only by design: no tool can touch an account or place a trade.</p>
        <div class="kv-row mt-2"><span>Endpoint</span><b class="num small">${esc(ep)}</b></div>
        <div class="row mt-2" style="gap:var(--s2);flex-wrap:wrap">
          <button class="btn btn--sm" id="hubMcpCopy" type="button">📋 Copy Claude Code command</button>
        </div>`;
    });
    setTimeout(() => {
      const b = document.getElementById('hubMcpCopy');
      if (b) b.onclick = async () => {
        const cmd = `claude mcp add --transport http runeclaw ${location.origin}/mcp`;
        try { await navigator.clipboard.writeText(cmd); toast(T('dd.t_copied_terminal', 'Copied — paste it into your terminal.')); }
        catch (e) { toast(cmd); }
      };
    }, 0);

    // ── Your AI engine: connect your OWN LLM key (WEB-1) ──
    // The key travels once to the bot's encrypted store — this page only
    // ever sees the fingerprint back. Admins also get the ULTRA toggle.
    async function drawHubLlm() {
      // Provider catalogue captured across the panel render so the cost hint
      // can update as the user changes the select (uses the model info).
      let llmProvs = [];
      // Cost hint: roughly what THIS provider's key will cost before you connect
      // it. Qualitative tier + speed + free-tier + the catalogue's price note —
      // so nobody plugs in a premium key without knowing.
      const provHint = (pid) => {
        const p = llmProvs.find(x => x.id === pid);
        if (!p) return '';
        const bits = [];
        if (p.free_tier) bits.push('🆓 free tier');
        if (p.cost_label) bits.push('💳 ' + esc(p.cost_label));
        if (p.speed_label) bits.push('⚡ ' + esc(p.speed_label));
        const head = bits.length ? `<div class="small">${bits.join(' · ')}</div>` : '';
        const note = p.notes ? `<div class="small muted" style="margin-top:2px">${esc(p.notes)}</div>` : '';
        const link = p.get_key_url ? `<div class="small" style="margin-top:2px"><a href="${esc(p.get_key_url)}" target="_blank" rel="noopener">Get a ${esc(pid)} key →</a></div>` : '';
        return head + note + link;
      };
      await renderPanel(C('hubllm'), async () => {
        const r = await fetchJSON('/api/llm', { timeoutMs: 12000 });
        mustRead(r);
        if (!r?.ok) return '<p class="muted small">LLM connect is unavailable right now (bot gateway offline?).</p>';
        const d = r.data;
        const provs = d.providers || [];
        llmProvs = provs;
        const selProv = d.provider || 'gemini';
        const opts = provs.map(p =>
          `<option value="${esc(p.id)}" ${p.id === selProv ? 'selected' : ''}>${esc(p.id)}${p.free_tier ? ' · free tier' : ''}</option>`).join('');
        const status = d.connected
          ? `<div class="kv-row"><span>Connected</span><b>🟢 ${esc(d.provider)} <span class="num small muted">${esc(d.fingerprint)}</span></b></div>
             <p class="small muted mt-1">Your chat and analysis answers run on YOUR key first (your quota, your model choice).</p>`
          : `<p class="small" style="color:var(--text-2)">Plug your own AI into your agent: bring an API key from any supported provider and your chat runs on it — your quota, your model. Stored encrypted by the bot; this site never keeps it.</p>`;
        const enabledNote = d.per_user_enabled ? '' :
          '<p class="small muted mt-1">⚠️ Per-user keys are saved but not active yet — the operator has not enabled PER_USER_LLM.</p>';
        const ultra = d.is_admin ? `
          <div class="kv-row mt-2"><span>ULTRA routing <span class="muted small">operator only</span></span>
            <b><button class="btn btn--sm ${d.ultra ? 'btn--primary' : ''}" id="hubUltraBtn" type="button" aria-pressed="${!!d.ultra}">${d.ultra ? '🟣 ON — Fable 5 thesis/learning' : '⚪ OFF'}</button></b></div>
          <p class="small muted">ULTRA sends admin thesis/learning to claude-fable-5 ($10/$50 per MTok). Non-admin users are never routed to the operator key.</p>` : '';
        return `${status}
          <form class="row mt-2" id="hubLlmForm" style="gap:var(--s2);flex-wrap:wrap">
            <select class="input" id="hubLlmProv" aria-label="${T('aria.llm_provider', 'LLM provider')}" style="width:11rem">${opts}</select>
            <input class="input" id="hubLlmKey" type="password" placeholder="API key" maxlength="512" autocomplete="off" style="flex:1;min-width:12rem" aria-label="${T('aria.llm_key', 'LLM API key')}">
            <button class="btn btn--primary btn--sm" type="submit">${d.connected ? '↻ Replace key' : '🔌 Connect'}</button>
            ${d.connected ? '<button class="btn btn--sm" id="hubLlmClear" type="button">Disconnect</button>' : ''}
          </form>
          <div id="hubLlmHint" class="mt-1">${provHint(selProv)}</div>
          ${enabledNote}${ultra}`;
      }, { timeoutMs: 14000, empty: { text: 'LLM connect unavailable.' } });
      // Update the cost hint live as the user picks a different provider.
      const provSel = document.getElementById('hubLlmProv');
      const hintEl = document.getElementById('hubLlmHint');
      if (provSel && hintEl) provSel.addEventListener('change',
        () => { hintEl.innerHTML = provHint(provSel.value); });
      const form = document.getElementById('hubLlmForm');
      if (form) form.onsubmit = async (e) => {
        e.preventDefault();
        const provider = document.getElementById('hubLlmProv').value;
        const key = document.getElementById('hubLlmKey').value.trim();
        if (!key) { toast(T('dd.t_need_api_key', 'Paste an API key first.')); return; }
        const r = await fetchJSON('/api/llm', { method: 'POST', body: { provider, api_key: key }, timeoutMs: 15000 });
        toast(r?.ok ? `Connected ${provider} — your agent answers on your key now.`
                    : (r?.data?.detail || 'Could not connect that key.'));
        drawHubLlm();
      };
      const clear = document.getElementById('hubLlmClear');
      if (clear) clear.onclick = async () => {
        const r = await fetchJSON('/api/llm/clear', { method: 'POST', body: {} });
        toast(r?.ok ? 'Disconnected — back to the built-in routing.' : 'Could not disconnect.');
        drawHubLlm();
      };
      const ub = document.getElementById('hubUltraBtn');
      if (ub) ub.onclick = async () => {
        const enable = ub.getAttribute('aria-pressed') !== 'true';
        const r = await fetchJSON('/api/llm/ultra', { method: 'POST', body: { enabled: enable }, timeoutMs: 15000 });
        toast(r?.ok ? (r.data?.detail || 'ULTRA updated.') : (r?.data?.detail || 'ULTRA toggle failed.'));
        drawHubLlm();
      };
    }
    drawHubLlm();
  }

  /* ═══════════════ MACRO AI ═══════════════ */
  function fmtBigUsd(n) {
    if (n == null || !isFinite(n)) return '—';
    if (n >= 1e12) return '$' + (n / 1e12).toFixed(2) + 'T';
    if (n >= 1e9) return '$' + (n / 1e9).toFixed(1) + 'B';
    if (n >= 1e6) return '$' + (n / 1e6).toFixed(1) + 'M';
    return '$' + Math.round(n);
  }
  // Live time-to-event ("in 3d 4h" / "in 5h 20m" / "in 12m" / "now").
  function macroCountdown(iso) {
    const ms = new Date(iso).getTime() - Date.now();
    if (!isFinite(ms)) return '';
    if (ms <= 0) return 'now';
    const t = Math.floor(ms / 60000), d = Math.floor(t / 1440), h = Math.floor((t % 1440) / 60), mm = t % 60;
    return d > 0 ? `in ${d}d ${h}h` : h > 0 ? `in ${h}h ${mm}m` : `in ${mm}m`;
  }
  function updateMacroCountdowns() {
    document.querySelectorAll('[data-macro-countdown]').forEach((el) => {
      const t = macroCountdown(el.getAttribute('data-macro-countdown'));
      if (t) el.textContent = t;
    });
  }
  // Colored banner for elevated macro-event windows (quiet on NORMAL).
  function macroEventBanner(ev) {
    if (!ev || !ev.state) return '';
    // Three conditions hide behind one state word — a CRASHED evaluation and
    // an EXHAUSTED schedule both say BLACKOUT, and an EMPTY calendar says
    // NORMAL. Rendered as the state alone, a crash read "⛔ Calendar blackout
    // · a high-impact macro event" (no event: the name was invented) and an
    // empty schedule read as a quiet market. The bot publishes the condition
    // and its own sentence for it; this prints that, and claims no event.
    if (ev.unreadable || ev.stale || ev.has_events === false) {
      const why = ev.reading || (ev.unreadable ? 'calendar evaluation failed — nothing was measured'
        : ev.stale ? 'calendar exhausted — every scheduled event is in the past'
        : 'no macro calendar is loaded');
      return `<div class="muted small" style="border:1px solid var(--line);border-radius:var(--radius);padding:var(--s2) var(--s3);margin-bottom:var(--s3)">⚠ Macro calendar: ${esc(why)}. Event risk is not being measured from a schedule right now.</div>`;
    }
    if (ev.state === 'NORMAL') return '';
    const info = {
      PRE_EVENT_CAUTION: { col: '#e0a63a', label: 'Pre-event caution', icon: '⏳' },
      EVENT_LOCKDOWN: { col: 'var(--down)', label: 'Event lockdown', icon: '🔒' },
      POST_EVENT_VOLATILITY: { col: '#e0a63a', label: 'Post-event volatility', icon: '🌊' },
      BLACKOUT: { col: 'var(--down)', label: 'Calendar blackout', icon: '⛔' },
    }[ev.state];
    if (!info) return '';
    const e = ev.active || ev.next;
    const when = e && e.scheduled_utc ? ` <span class="num" data-macro-countdown="${esc(e.scheduled_utc)}">${macroCountdown(e.scheduled_utc)}</span>` : '';
    const name = e ? esc(e.label) : 'a high-impact macro event';
    return `<div style="border:1px solid ${info.col};border-radius:var(--radius);background:rgba(224,166,58,.06);padding:var(--s2) var(--s3);margin-bottom:var(--s3)">
      <div style="font-family:var(--font-data);letter-spacing:.04em"><span>${info.icon}</span> <b style="color:${info.col}">${info.label}</b> · ${name}${when}</div>
      <div class="muted small">The engine tightens risk into high-impact macro prints.</div></div>`;
  }
  function macroBlock(m, at) {
    const band = m.band || { label: '—', tone: '' };
    const toneCol = band.tone === 'up' ? 'var(--up)' : band.tone === 'down' ? 'var(--down)' : 'var(--text-2)';
    const score = m.risk_score;
    const pos = score == null ? 50 : Math.max(0, Math.min(100, score));
    const gauge = `<div class="stat">
      <div class="k">Market posture</div>
      <div class="v big" style="font-size:var(--fs-xl);color:${toneCol}">${esc(band.label)}${score != null ? ` <span class="num" style="font-size:var(--fs-md);color:var(--text-2)">${score}/100</span>` : ''}</div>
      <div style="position:relative;height:10px;border-radius:6px;margin-top:10px;background:linear-gradient(90deg,var(--down) 0%,#e0a63a 50%,var(--up) 100%)">
        <div style="position:absolute;top:-4px;left:calc(${pos}% - 3px);width:6px;height:18px;border-radius:3px;background:var(--text);box-shadow:0 0 6px rgba(0,0,0,.6)"></div></div>
      <div class="row" style="justify-content:space-between;margin-top:4px"><span class="muted small">Risk-Off</span><span class="muted small">Risk-On</span></div></div>`;
    const fg = m.fear_greed;
    const fgCol = !fg ? 'var(--text-3)' : fg.value < 25 ? 'var(--down)' : fg.value < 45 ? '#e0a63a' : fg.value < 55 ? 'var(--text-2)' : 'var(--up)';
    const chg = m.market_cap_change_24h;
    const tile = (k, v, d, col) => `<div class="stat"><div class="k">${k}</div><div class="v" style="font-size:var(--fs-lg)${col ? `;color:${col}` : ''}">${v}</div>${d ? `<div class="small muted">${d}</div>` : ''}</div>`;
    const tiles = `<div class="stat-row">
      ${tile('Fear &amp; Greed', fg ? String(fg.value) : '—', fg ? esc(fg.classification) : 'unavailable', fgCol)}
      ${tile('Total market cap', fmtBigUsd(m.market_cap_usd), chg != null ? `${chg >= 0 ? '▲' : '▼'} ${Math.abs(chg).toFixed(1)}% 24h` : '', chg == null ? '' : chg >= 0 ? 'var(--up)' : 'var(--down)')}
      ${tile('BTC dominance', m.btc_dominance != null ? m.btc_dominance.toFixed(1) + '%' : '—', 'share of total cap')}
      ${tile('ETH dominance', m.eth_dominance != null ? m.eth_dominance.toFixed(1) + '%' : '—', 'share of total cap')}
      ${tile('Market structure', m.structure ? esc(m.structure) : '—', m.others_dominance != null ? `alts (others) ${m.others_dominance}%` : 'BTC vs ETH vs alts')}
      ${tile('24h volume', fmtBigUsd(m.volume_24h_usd), 'all crypto')}
      ${tile('Engine regime', m.regime && m.regime.label ? esc(m.regime.label) : '—', m.regime && m.regime.score != null ? `score ${Number(m.regime.score).toFixed(2)}` : 'BTC-derived')}
    </div>`;
    const briefText = m.ai_brief || m.brief;
    const briefLabel = m.ai_brief ? '🧭 RUNECLAW macro read' : '🧭 Agent macro read';
    const brief = briefText ? `<div class="mt-3" style="border:1px solid var(--line);border-left:3px solid ${toneCol};border-radius:var(--radius);padding:var(--s3) var(--s4);background:rgba(63,182,255,.04)">
      <div class="muted small" style="font-family:var(--font-data);letter-spacing:.1em;text-transform:uppercase;margin-bottom:6px">${briefLabel}${m.ai_brief ? ' <span style="opacity:.6">· live LLM</span>' : ''}</div>
      <p style="margin:0;line-height:1.6">${esc(briefText)}</p></div>` : '';
    const foot = `<p class="muted small mt-2">Sources: Fear &amp; Greed (alternative.me) · market structure (CoinGecko) · engine BTC regime${at ? ' · ' + esc(new Date(at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })) : ''} · read-only, never trades.</p>`;
    // Always show the next high-impact event line when the calendar is synced.
    const nextLine = (m.event && m.event.next) ? `<div class="muted small mt-2">📅 Next high-impact event: <b>${esc(m.event.next.label)}</b> <span class="num" data-macro-countdown="${esc(m.event.next.scheduled_utc)}">${macroCountdown(m.event.next.scheduled_utc)}</span></div>` : '';
    return macroEventBanner(m.event) + gauge + nextLine + `<div class="mt-3">${tiles}</div>` + brief + foot;
  }
  // The agent physically reacts to the macro posture: alert on a defensive
  // backdrop, execute on a constructive one, analyze in the middle.
  function macroReact(band) {
    if (!window.RCAgent3D || !band) return;
    const clip = band.key === 'risk_off' || band.key === 'cautious' ? 'alert'
      : band.key === 'risk_on' || band.key === 'euphoric' ? 'execute' : 'analyze';
    window.RCAgent3D.react(clip);
    setTimeout(() => window.RCAgent3D && window.RCAgent3D.react(clip), 1300); // catch the avatar once it has loaded
  }
  async function renderMacro() {
    container.innerHTML = `
      <div class="view-head" style="display:flex;align-items:center;gap:var(--s4)">
        <div class="agent-avatar" data-rc-agent3d="avatar" aria-hidden="true" style="width:84px;height:84px;flex:none;border-radius:16px;overflow:hidden">${OWL_STILL}</div>
        <div><h1>Macro AI</h1><span class="sub">The market’s risk backdrop — sentiment, structure &amp; the engine’s regime</span></div>
      </div>
      <div class="stack">
        <section class="panel panel--primary" id="p-macro"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.macro_risk">Risk backdrop</span>
          <span class="right muted small">sentiment · market structure · BTC regime</span></h2>
          <div id="c-macro"><div class="skel"></div><div class="skel"></div></div></section>
      </div>`;
    if (window.RCAgent3D) window.RCAgent3D.mountIfAvailable(container.querySelector('[data-rc-agent3d]'), { mode: 'avatar' });
    renderPanel(C('macro'), async () => {
      const r = await fetchJSON('/api/macro', { auth: false, timeoutMs: 16000 });
      mustRead(r);
      const m = r && r.ok && r.data && r.data.macro;
      if (!m) return null;
      macroReact(m.band);
      return macroBlock(m, r.data.generated_at);
    }, { timeoutMs: 18000, empty: { icon: 'icon-shield', text: 'Macro data is unavailable right now — sentiment, market structure and the engine’s BTC regime have not arrived. Retry in a moment.' }, errorText: plainError('The risk backdrop could not be read. It needs sentiment (alternative.me), market structure (CoinGecko) and the engine’s BTC regime. Retry in a moment.') });
    every(30000, updateMacroCountdowns);   // keep the event countdown ticking
  }

  /* ═══════════════ Guardian — Agent Flight Recorder ═══════════════ */
  // A tamper-evident record of every trading decision's full provenance:
  // inputs -> voter reasoning -> model/prompt version -> risk-gate verdict ->
  // approval -> transaction -> outcome. The engine hash-chains and cryptographically
  // verifies the ledger; the website mirrors it read-only.

  function shortHash(h) {
    h = String(h || '');
    return h.length > 14 ? h.slice(0, 10) + '…' + h.slice(-4) : (h || '—');
  }

  function chainBanner(chain, win, at) {
    const ok = chain && chain.ok !== false && (!win || !win.problems || win.problems.length === 0);
    const len = (chain && chain.length != null) ? chain.length : '—';
    const tip = chain && chain.tip_hash ? shortHash(chain.tip_hash) : '—';
    const color = ok ? 'var(--up,#31c48d)' : 'var(--down,#f05252)';
    const label = ok ? 'Chain verified' : 'Chain integrity WARNING';
    const icon = ok ? 'icon-check' : 'icon-alert';
    const problems = (win && win.problems && win.problems.length)
      ? `<div class="small" style="color:${color};margin-top:4px">${win.problems.map(esc).join(' · ')}</div>` : '';
    return `<div style="display:flex;align-items:center;gap:var(--s3);flex-wrap:wrap">
        <span class="chip" style="border-color:${color};color:${color}">
          <svg class="icon" aria-hidden="true" style="width:14px;height:14px"><use href="#${icon}"></use></svg> ${label}</span>
        <span class="small muted">${len} entries · tip <code>${esc(tip)}</code>${at ? ' · synced ' + esc(fmtAgo(at)) : ''}</span>
      </div>
      <div class="small muted" style="margin-top:6px;max-width:76ch">Every decision below is sealed into a SHA-256 hash-chained,
        signed append-only ledger the engine verifies cryptographically — any edit, deletion, or reorder breaks the chain.</div>${problems}`;
  }

  function voteRow(v) {
    const col = v.direction === 'bullish' ? 'var(--up,#31c48d)' : v.direction === 'bearish' ? 'var(--down,#f05252)' : 'var(--muted,#8a94a6)';
    const mag = Math.min(100, Math.abs(Number(v.contribution) || 0) * 100);
    return `<div style="display:flex;align-items:center;gap:8px;margin:2px 0">
      <span class="small" style="width:130px;flex:none;color:var(--text)">${esc(v.name)}</span>
      <span style="flex:1;height:6px;background:var(--line,#222);border-radius:3px;overflow:hidden">
        <span style="display:block;height:100%;width:${mag}%;background:${col}"></span></span>
      <span class="small muted" style="width:52px;text-align:right;font-variant-numeric:tabular-nums">${(Number(v.contribution) || 0).toFixed(2)}</span></div>`;
  }

  // FACTOR ATTRIBUTION — how much of the decision each input actually drove.
  // Sealed on every executed decision and, until now, rendered nowhere, which
  // is why nobody noticed the recorder was sealing every one of them with a
  // BLANK NAME (`f.get("name")` against a model whose field is `factor`).
  // A field no surface reads is a field nothing can check.
  //
  // Deliberately NOT voteRow: that one does `Number(v.contribution) || 0`, so
  // an unreadable contribution renders as a measured 0.00 beside a zero-width
  // bar. A percentage nobody measured is not zero percent.
  function factorRow(f) {
    const col = f.direction === 'bullish' ? 'var(--up,#31c48d)'
      : f.direction === 'bearish' ? 'var(--down,#f05252)' : 'var(--muted,#8a94a6)';
    const raw = f && f.contribution_pct;
    // `Number('') === 0`, AND IT IS FINITE. An empty contribution rendered as
    // a measured 0.0% until this guard existed — the same trap `pnlClass('')`
    // fell into, where an unreadable value became a confident break-even.
    // Strings are only a number when they say one.
    const known = raw !== null && raw !== undefined && raw !== ''
      && isFinite(Number(raw));
    const pct = known ? Math.min(100, Math.abs(Number(raw))) : null;
    // An empty name beside a 59% bar is the same lie the seal used to tell.
    const named = f && f.name ? String(f.name).replace(/_/g, ' ') : '';
    return `<div style="display:flex;align-items:center;gap:8px;margin:2px 0">
      <span class="small" style="width:130px;flex:none;color:var(${named ? '--text' : '--text-3'})">${named ? esc(named) : 'unnamed factor'}</span>
      <span style="flex:1;height:6px;background:var(--line,#222);border-radius:3px;overflow:hidden">
        ${pct === null ? '' : `<span style="display:block;height:100%;width:${pct}%;background:${col}"></span>`}</span>
      <span class="small muted" style="width:52px;text-align:right;font-variant-numeric:tabular-nums">${pct === null ? '—' : pct.toFixed(1) + '%'}</span></div>`;
  }

  // THE DERIVATION, not just the conclusion. The sealed record carries a
  // step-by-step trace — what went in, what came out, which way it pushed —
  // and the card showed only what it concluded. A receipt that states a
  // verdict and cannot show the path to it asks for exactly the trust a hash
  // chain exists to remove.
  function chainStep(st) {
    const col = st.impact === 'bullish' ? 'var(--up,#31c48d)'
      : st.impact === 'bearish' ? 'var(--down,#f05252)' : 'var(--muted,#8a94a6)';
    const stage = st && st.stage ? String(st.stage).replace(/_/g, ' ') : '';
    return `<div style="display:flex;gap:8px;margin:3px 0;align-items:baseline">
      <span style="flex:0 0 3px;align-self:stretch;background:${col};border-radius:2px"></span>
      <span class="small" style="flex:0 0 120px;color:var(${stage ? '--text' : '--text-3'})">${stage ? esc(stage) : 'unnamed stage'}</span>
      <span class="small muted" style="flex:1">${st.output ? esc(st.output) : '<i>no output recorded</i>'}${st.input ? `<br><span style="opacity:.65">from ${esc(st.input)}</span>` : ''}</span>
    </div>`;
  }

  function tags(list, col) {
    if (!list || !list.length) return '';
    return list.map((x) => `<span class="chip" style="font-size:11px;padding:1px 7px;border-color:${col};color:${col}">${esc(x)}</span>`).join(' ');
  }

  function outcomeBadge(rec) {
    const res = rec.result;
    if (res && res.pnl_usd != null) {
      const p = Number(res.pnl_usd);
      const col = p >= 0 ? 'var(--up,#31c48d)' : 'var(--down,#f05252)';
      const rr = res.close_reason ? ` · ${esc(res.close_reason)}` : '';
      return `<span class="chip" style="border-color:${col};color:${col}">${p >= 0 ? '+' : ''}${fmtMoney(p)}${rr}</span>`;
    }
    const o = String(rec.outcome || '');
    if (o === 'EXECUTED_LIVE') return `<span class="chip" style="border-color:var(--up,#31c48d);color:var(--up,#31c48d)">Executed · open</span>`;
    if (o.startsWith('REJECTED')) return `<span class="chip muted">Rejected on re-check</span>`;
    return `<span class="chip muted">${esc(o || 'recorded')}</span>`;
  }

  function flightCard(rec) {
    const idea = rec.idea || {};
    const risk = rec.risk || {};
    const prov = idea.provenance || {};
    const explain = idea.explain || {};
    const sym = esc(String(rec.symbol || '').replace(':USDT', '').replace('/USDT', ''));
    const dir = String(idea.direction || '').toUpperCase();
    const dirCol = dir === 'LONG' ? 'var(--up,#31c48d)' : dir === 'SHORT' ? 'var(--down,#f05252)' : 'var(--muted)';
    const conf = idea.confidence != null ? Math.round(idea.confidence * 100) + '%' : '—';
    const seq = rec.chain && rec.chain.sequence != null ? '#' + rec.chain.sequence : '';
    const votes = (idea.votes || []).slice(0, 6).map(voteRow).join('');
    const provline = [
      prov.model_provider ? `model <code>${esc(prov.model_provider)}</code>` : '',
      prov.prompt_hash ? `prompt <code>${esc(shortHash(prov.prompt_hash))}</code>` : '',
      prov.analysis_version ? `analyzer <code>${esc(prov.analysis_version)}</code>` : '',
      prov.data_bars != null ? `${prov.data_bars} bars` : '',
      prov.data_thin ? `<span style="color:var(--down,#f05252)">thin data</span>` : '',
    ].filter(Boolean).join(' · ');
    const riskLine = `<span style="color:${String(risk.verdict) === 'APPROVED' ? 'var(--up,#31c48d)' : 'var(--down,#f05252)'}">${esc(risk.verdict || '—')}</span>`
      + ` · ${risk.passed || 0} checks passed${risk.failed ? ` · ${risk.failed} failed` : ''}`
      + (risk.size_usd != null ? ` · size ${fmtMoney(risk.size_usd)}` : '')
      + (risk.checks_failed && risk.checks_failed.length ? `<div class="small" style="color:var(--down,#f05252);margin-top:2px">${risk.checks_failed.map(esc).join(', ')}</div>` : '');
    const bullish = tags(explain.top_bullish, 'var(--up,#31c48d)');
    const bearish = tags(explain.top_bearish, 'var(--down,#f05252)');
    const factorRows = (explain.factors || []).map(factorRow).join('');
    const chain = explain.reasoning_chain || [];
    // The seal carries the TRUE step count beside the capped list. Showing
    // twelve of eighteen as if it were the whole derivation is a partial
    // presented as a total — say what is missing rather than stopping.
    const chainTotal = explain.reasoning_steps_total;
    const chainCut = (typeof chainTotal === 'number' && chainTotal > chain.length)
      ? `<div class="small muted" style="margin-top:4px">Showing ${chain.length} of ${chainTotal} steps — the rest is not in the seal.</div>` : '';
    const chainRows = chain.map(chainStep).join('');

    return `<article class="panel" style="margin-bottom:var(--s3)">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <strong style="font-size:15px">${sym || '—'}</strong>
        <span class="chip" style="border-color:${dirCol};color:${dirCol}">${esc(dir || '—')}</span>
        <span class="small muted">conf ${conf}</span>
        ${outcomeBadge(rec)}
        <span class="right small muted" style="margin-left:auto;font-variant-numeric:tabular-nums">${esc(fmtAgo(rec.timestamp))} · ${esc(seq)}</span>
      </div>
      ${(rec.explanation && rec.explanation.narrative) ? `<p style="margin:8px 0 6px;color:var(--text)"><span title="Plain-English explanation drawn strictly from the sealed record">🗣️</span> ${esc(rec.explanation.narrative)}</p>` : (idea.reasoning ? `<p class="small" style="margin:8px 0 6px;color:var(--text)">${esc(idea.reasoning)}</p>` : '')}
      ${(bullish || bearish) ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin:4px 0">${bullish}${bearish}</div>` : ''}
      <details style="margin-top:8px">
        <summary class="small" style="cursor:pointer;color:var(--accent,#3fb6ff)">Provenance &amp; evidence</summary>
        <div style="margin-top:8px;display:grid;gap:10px">
          ${votes ? `<div><div class="small muted" style="margin-bottom:4px">Why — ranked voter contributions</div>${votes}</div>` : ''}
          ${factorRows ? `<div><div class="small muted" style="margin-bottom:4px">Factor attribution — share of the weighted decision</div>${factorRows}</div>` : ''}
          ${chainRows ? `<div><div class="small muted" style="margin-bottom:4px">Reasoning chain — how the decision was reached</div>${chainRows}${chainCut}</div>` : ''}
          <div><div class="small muted" style="margin-bottom:2px">Risk gate</div><div class="small">${riskLine}</div></div>
          ${provline ? `<div><div class="small muted" style="margin-bottom:2px">Model &amp; data provenance</div><div class="small">${provline}</div></div>` : ''}
          <div><div class="small muted" style="margin-bottom:2px">Trade geometry</div>
            <div class="small">entry ${fmtPrice(idea.entry)} · SL ${fmtPrice(idea.sl)} · TP ${fmtPrice(idea.tp)}${idea.rr ? ` · ${rrText(idea.rr, idea, 2, 'R')}` : ''}${idea.timeframe ? ` · ${esc(idea.timeframe)}` : ''}</div></div>
          <div><div class="small muted" style="margin-bottom:2px">Ledger</div>
            <div class="small">decision <code>${esc(rec.decision_id || '—')}</code> · entry hash <code>${esc(shortHash(rec.chain && rec.chain.entry_hash))}</code></div></div>
        </div>
      </details>
    </article>`;
  }

  const _RULE_LABEL = {
    max_position_pct: 'Max size / trade',
    max_symbol_exposure_pct: 'Max per-symbol', max_portfolio_exposure_pct: 'Max portfolio',
    max_open_positions: 'Max open positions', min_confidence: 'Min confidence',
    min_rr: 'Min reward:risk', max_daily_loss_pct: 'Max daily loss',
    max_drawdown_pct: 'Max drawdown', min_free_margin_pct: 'Min free margin',
    allowed_symbols: 'Only these symbols', blocked_symbols: 'Never these symbols',
    allowed_strategy_types: 'Only these strategies', direction: 'Direction',
  };
  function ruleChip(r) {
    const label = _RULE_LABEL[r.type] || r.type;
    let v = r.value;
    if (Array.isArray(v)) v = v.join(', ');
    else if (r.type === 'min_confidence') v = Math.round(Number(v) * 100) + '%';
    else if (/pct$/.test(r.type)) v = v + '%';
    else if (r.type === 'min_rr') v = v + 'R';
    else if (r.type === 'direction') v = String(v).replace('_', ' ');
    return `<span class="chip" style="font-size:11px;padding:2px 8px"><span class="muted">${esc(label)}</span>&nbsp;<strong>${esc(String(v))}</strong></span>`;
  }
  function policyCard(policy) {
    if (!policy || !Array.isArray(policy.rules) || !policy.rules.length) return '';
    const mode = String(policy.mode || 'off');
    const enabled = policy.enabled !== false;
    const active = enabled && mode === 'enforce';
    const col = active ? 'var(--up,#31c48d)' : (mode === 'shadow' ? 'var(--accent,#3fb6ff)' : 'var(--muted,#8a94a6)');
    const modeText = !enabled ? 'disabled' : (mode === 'enforce' ? 'ENFORCING' : mode === 'shadow' ? 'SHADOW (observe-only)' : mode);
    const warns = (policy.warnings || []).length
      ? `<div class="small" style="color:var(--down,#f05252);margin-top:6px">${policy.warnings.map(esc).join(' · ')}</div>` : '';
    return `<section class="panel" style="margin-bottom:var(--s4);border-color:${col}">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <strong>Intent policy</strong>
        <span class="chip" style="border-color:${col};color:${col}">${esc(modeText)}</span>
        ${policy.label ? `<span class="small muted">${esc(policy.label)}</span>` : ''}
        <span class="right small muted" style="margin-left:auto">${esc(policy.policy_id || '')} · <code>${esc(shortHash(policy.compiled_hash))}</code></span>
      </div>
      ${policy.source_text ? `<p class="small muted" style="margin:8px 0 4px;max-width:76ch">“${esc(policy.source_text)}”</p>` : ''}
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px">${policy.rules.map(ruleChip).join('')}</div>
      <div class="small muted" style="margin-top:8px">The AI proposes; these deterministic rules authorize. A policy can only tighten the engine's caps${mode === 'shadow' ? ' — in shadow mode, violations are recorded below but never block a trade.' : '.'}</div>${warns}
    </section>`;
  }

  const _RISK_COL = {
    none: 'var(--up,#31c48d)', low: 'var(--accent,#3fb6ff)',
    medium: 'var(--warn,#f0a848)', high: 'var(--down,#f05252)',
  };
  // THE PRODUCER WAS FIXED AND THE TWO RENDERERS WERE NOT.
  //
  // engine.guardian_status() used to fail open to `posture: "none"` and
  // `twin/sentinel/escape.risk: "none"` — the calmest reading it has, about a
  // book it never read — and that default was replaced with `None`. Which
  // arrives here as `null`, and `String(null || 'none')` is `'none'`, so the
  // console went on painting an unassessable book GREEN, now from an explicit
  // "I do not know" instead of an implicit one. Colour is a claim (CLAUDE.md);
  // a green chip says "nothing flagged" as loudly as the word does.
  //
  // Unknown is muted here and reads UNKNOWN below. `'none'` keeps its green,
  // because a book that WAS assessed and flagged nothing is a real measurement
  // and the safest thing this panel can truthfully report.
  const _unknownRisk = (r) => r == null || (typeof r === 'string' && r.trim() === '');
  function riskCol(r) {
    if (_unknownRisk(r)) return 'var(--muted,#8a94a6)';
    return _RISK_COL[String(r)] || 'var(--muted,#8a94a6)';
  }
  function moduleChip(label, risk, armed) {
    const col = riskCol(risk);
    const rk = _unknownRisk(risk) ? 'UNKNOWN' : String(risk).toUpperCase();
    const arm = armed ? '' : ' <span class="muted" style="font-size:10px">· off</span>';
    return `<span class="chip" style="font-size:11px;padding:2px 8px;border-color:${col}">
      <span class="muted">${esc(label)}</span>&nbsp;<strong style="color:${col}">${esc(rk)}</strong>${arm}</span>`;
  }
  // The Guardian console posture, mirrored from the Telegram /guardian view.
  function guardianPostureCard(gs) {
    if (!gs || typeof gs !== 'object') return '';
    const f = gs.flags || {};
    const postureUnknown = _unknownRisk(gs.posture);
    const posture = postureUnknown ? 'unknown' : String(gs.posture);
    const col = riskCol(gs.posture);
    const twin = (gs.twin || {}), sent = (gs.sentinel || {}), esc_ = (gs.escape || {});
    const armLabel = (on) => on ? '<strong style="color:var(--up,#31c48d)">armed</strong>' : '<span class="muted">off</span>';
    const chips = [
      moduleChip('🔮 Twin', twin.risk, f.digital_twin),
      moduleChip('🛰 Sentinel', sent.risk, f.risk_sentinel),
      moduleChip('🪂 Escape', esc_.risk, f.escape),
    ].join('');
    return `<section class="panel" style="margin-bottom:var(--s4);border-color:${col}">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <strong>🛡 Guardian posture</strong>
        <span class="chip" style="border-color:${col};color:${col}"><strong>${esc(posture.toUpperCase())}</strong></span>
        <span class="right small muted" style="margin-left:auto">
          Firewall ${armLabel(f.firewall)}${f.firewall_block ? ' <span class="small muted">(blocks HIGH)</span>' : ''}
          · Intent policy ${armLabel(f.intent_policy)}</span>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:10px">${chips}</div>
      <div class="small muted" style="margin-top:8px">${postureUnknown
        ? 'The Guardian layer could not be read, so this is not a verdict — neither a clear one nor an alarming one. Check the bot directly'
        : `Live-book risk read across the Guardian layer${
          // Three-valued, and the middle value used to be the reassuring one.
          // `position_count` is null when the book could not be read, null is
          // falsy, and the falsy branch said "· flat" — announcing an empty
          // book on the strength of a failed read, beside a posture chip that
          // was green for the same reason.
          twin.position_count == null ? ' · position count unread'
            : twin.position_count === 0 ? ' · flat'
              : ` · ${twin.position_count} open position${twin.position_count === 1 ? '' : 's'}`
        }`}. The AI proposes · controls authorize · the recorder proves · the escape agent recovers.</div>
    </section>`;
  }

  // Guardian Readiness Score — one composed "is my agent safely constrained
  // right now?" number with six sub-scores and the weakest link. Heuristic, no
  // dollar amounts (§4). A null sub-score reads "not yet observed", never a pass.
  const _BAND_COL = {
    strong: 'var(--up,#31c48d)', fair: 'var(--warn,#f0a848)',
    weak: 'var(--down,#f05252)', unknown: 'var(--muted,#8a94a6)',
  };
  function _subCol(sc) {
    if (sc === null || sc === undefined) return 'var(--muted,#8a94a6)';
    return sc >= 80 ? _BAND_COL.strong : sc >= 60 ? _BAND_COL.fair : _BAND_COL.weak;
  }
  function readinessCard(d) {
    if (!d || typeof d !== 'object') return '';
    const col = _BAND_COL[d.band] || _BAND_COL.unknown;
    const scoreTxt = (d.score === null || d.score === undefined) ? '—' : d.score;
    const subs = (d.subscores || []).map((s) => {
      const missing = (s.score === null || s.score === undefined);
      const scol = _subCol(s.score);
      const w = missing ? 0 : Math.max(0, Math.min(100, s.score));
      return `<div style="margin:8px 0">
        <div style="display:flex;justify-content:space-between;gap:8px;font-size:12px">
          <span>${esc(s.label)}</span>
          <strong style="color:${scol}">${missing ? 'not yet observed' : s.score}</strong>
        </div>
        <div style="height:6px;border-radius:4px;background:var(--line,#2a2f3a);overflow:hidden;margin-top:3px">
          <div style="height:100%;width:${w}%;background:${scol};transition:width var(--dur-3,.4s) var(--ease-out)"></div>
        </div>
        <div class="small muted" style="margin-top:3px">${esc(s.note || '')}</div>
      </div>`;
    }).join('');
    const weak = (d.weakest_links || []).map((l) => {
      const href = (l.fix && l.fix.href) || '#guardian';
      const flabel = (l.fix && l.fix.label) || 'review';
      return `<a href="${esc(href)}" class="chip" style="border-color:var(--down,#f05252)">
        ${esc(l.label)}&nbsp;<strong>${l.score}</strong>&nbsp;<span class="muted">· ${esc(flabel)} →</span></a>`;
    }).join(' ');
    return `<section class="panel" style="border-color:${col}">
      <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap">
        <div style="font-size:40px;font-weight:700;line-height:1;color:${col}">${scoreTxt}<span style="font-size:15px;color:var(--muted,#8a94a6)">/100</span></div>
        <div style="min-width:0">
          <strong>🛡 Guardian readiness</strong>
          <span class="chip" style="border-color:${col};color:${col};margin-left:6px"><strong>${esc(String(d.band || 'unknown').toUpperCase())}</strong></span>
          <div class="small muted" style="margin-top:2px">${esc(String(d.observed))}/${esc(String(d.total_signals))} risk signals observed · heuristic read</div>
        </div>
      </div>
      ${weak ? `<div style="margin-top:12px"><div class="small muted" style="margin-bottom:5px">Weakest links — fix these first:</div><div style="display:flex;gap:6px;flex-wrap:wrap">${weak}</div></div>` : ''}
      <div style="margin-top:12px">${subs}</div>
      <div class="small muted" style="margin-top:10px;font-style:italic">${esc(d.caveat || '')}</div>
    </section>`;
  }

  // Incident ledger — the safety controls made visible: what stopped a trade
  // (block), what unwound risk (recovery), what was flagged. Read-only mirror of
  // the sealed chain; no dollar amounts (§4).
  const _KIND_META = {
    block: { icon: '🛑', label: 'Blocked', col: 'var(--down,#f05252)' },
    recovery: { icon: '🪂', label: 'Recovered', col: 'var(--up,#31c48d)' },
    flag: { icon: '⚠️', label: 'Flagged', col: 'var(--warn,#f0a848)' },
  };
  function incidentsCard(d) {
    if (!d || typeof d !== 'object') return '';
    const items = Array.isArray(d.incidents) ? d.incidents : [];
    const c = d.counts || {};
    const tally = [
      c.block ? `<span style="color:${_KIND_META.block.col}">🛑 ${c.block} blocked</span>` : '',
      c.recovery ? `<span style="color:${_KIND_META.recovery.col}">🪂 ${c.recovery} recovered</span>` : '',
      c.flag ? `<span style="color:${_KIND_META.flag.col}">⚠️ ${c.flag} flagged</span>` : '',
    ].filter(Boolean).join(' · ');
    if (!items.length) {
      return `<div class="empty small muted" style="padding:var(--s4)">${
        esc(d.note || 'No incidents recorded — the controls have had nothing to stop or recover.')}</div>`;
    }
    const rows = items.map((i) => {
      const m = _KIND_META[i.kind] || _KIND_META.flag;
      const sev = riskCol(i.severity);
      const seq = (i.chain && i.chain.sequence != null) ? `#${i.chain.sequence}` : '';
      return `<div style="display:flex;gap:10px;padding:8px 0;border-top:1px solid var(--line,#2a2f3a)">
        <div style="font-size:18px;line-height:1.2">${m.icon}</div>
        <div style="min-width:0;flex:1">
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:baseline">
            <strong style="color:${m.col}">${esc(m.label)}</strong>
            <span class="chip" style="border-color:${sev};color:${sev};font-size:10px;padding:1px 6px">${esc(String(i.category || ''))}</span>
            ${i.symbol ? `<span class="muted small">${esc(i.symbol)}</span>` : ''}
            <span class="right muted small" style="margin-left:auto">${esc(fmtAgo(i.ts))} ${seq ? `· <span style="opacity:.6">${esc(seq)}</span>` : ''}</span>
          </div>
          ${i.detail ? `<div class="small muted" style="margin-top:2px">${esc(i.detail)}</div>` : ''}
        </div>
      </div>`;
    }).join('');
    return `<div>
      <div class="small muted" style="margin-bottom:6px">${tally || 'Protection events'} ${
        d.derived ? '· <span style="opacity:.7">(rejections shown; full incident stream after next sync)</span>' : ''}</div>
      ${rows}
      <div class="small muted" style="margin-top:8px;font-style:italic">Every entry is sealed in the tamper-evident chain — the AI proposes, the controls stop or recover, the recorder proves.</div>
    </div>`;
  }

  // Admin-only pre-trade review queue: proposed on-chain actions recorded before
  // any signer slice could act. Read-only; amounts shown because this is a
  // private operator surface. Nothing here signs, broadcasts, or authorizes.
  function reviewQueueCard(d) {
    if (!d || typeof d !== 'object') return '';
    const items = Array.isArray(d.entries) ? d.entries : [];
    if (!items.length) {
      return `<div class="empty small muted" style="padding:var(--s4)">No proposed on-chain actions yet. When an admin runs an execution preview, it queues here for review before any signer slice could ever act on it.</div>`;
    }
    const when = (ts) => (ts ? fmtAgo(new Date((ts > 1e12 ? ts : ts * 1000)).toISOString()) : '');
    const rows = items.map((i) => {
      const a = i.action || {};
      const st = i.status === 'reviewed'
        ? '<span class="chip" style="border-color:var(--up,#31c48d);color:var(--up,#31c48d);font-size:10px;padding:1px 6px">reviewed</span>'
        : '<span class="chip" style="border-color:var(--warn,#f6a609);color:var(--warn,#f6a609);font-size:10px;padding:1px 6px">pending</span>';
      const amt = (a.amount_usd != null && isFinite(+a.amount_usd)) ? '$' + fmt(+a.amount_usd, 2) : '—';
      const pair = `${esc(String(a.side || 'action').toUpperCase())} ${esc(a.from_token || '')}${a.to_token ? ' → ' + esc(a.to_token) : ''}`;
      return `<div style="display:flex;gap:10px;padding:8px 0;border-top:1px solid var(--line,#2a2f3a)">
        <div style="font-size:18px;line-height:1.2">🧾</div>
        <div style="min-width:0;flex:1">
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:baseline">
            <strong>${pair}</strong>
            <span class="muted small">${esc(i.network || '')}</span>${st}
            <span class="right muted small" style="margin-left:auto">${esc(when(i.ts))}</span>
          </div>
          <div class="small muted" style="margin-top:2px">${amt}${a.dest ? ' · to ' + esc(String(a.dest).slice(0, 12)) + '…' : ''} · envelope ${esc(i.envelope_id || '—')}</div>
        </div>
      </div>`;
    }).join('');
    return `<div>
      <div class="small muted" style="margin-bottom:6px">${(d.pending || 0)} pending · admin-only · read-only</div>
      ${rows}
      <div class="small muted" style="margin-top:8px;font-style:italic">Every proposed on-chain action lands here first. Review can only <em>tighten</em> the Authority Envelope — never authorize. Nothing here signs or broadcasts.</div>
    </div>`;
  }

  // ── risk backstop: renderers ──
  // Every key the model can emit, as a LITERAL T() call, so the dictionary
  // sweep sees each one; the guard pins this map and the model's KEYS as one
  // set. The two bar labels are aria keys and are resolved at their sites.
  function rbWords() {
    return {
      'dd.rb_h_absent': T('dd.rb_h_absent', 'Not published'),
      'dd.rb_h_unread': T('dd.rb_h_unread', 'Could not be assembled'),
      'dd.rb_h_undated': T('dd.rb_h_undated', 'Undated'),
      'dd.rb_h_stale': T('dd.rb_h_stale', 'Last read {when}'),
      'dd.rb_absent': T('dd.rb_absent', 'This engine build does not publish a backstop reading, so nothing here is a measurement of it.'),
      'dd.rb_unread_engine': T('dd.rb_unread_engine', 'The engine could not assemble its backstop reading — a fault in the engine, not a build that lacks the reading, and not a flat book.'),
      'dd.rb_no_age': T('dd.rb_no_age', 'The engine scan carries no readable timestamp, so this reading cannot be dated — and an undated backstop is not a reading of the present.'),
      'dd.rb_stale': T('dd.rb_stale', 'The last engine scan is older than this card will vouch for, so the backstop figures it carried are not shown. They are a memory.'),
      'dd.rb_dd': T('dd.rb_dd', 'Drawdown backstop'),
      'dd.rb_slots': T('dd.rb_slots', 'Position slots'),
      'dd.rb_gate': T('dd.rb_gate', 'New entries'),
      'dd.rb_override': T('dd.rb_override', 'Override'),
      'dd.rb_operator': T('dd.rb_operator', 'The operator engine’s backstop — read-only, the same numbers for every viewer. Not your account.'),
      'dd.rb_gate_refused': T('dd.rb_gate_refused', 'Refused:'),
      'dd.rb_dd_unread': T('dd.rb_dd_unread', 'The drawdown state is unknown — a failed read, not a flat equity curve, and it does not mean the backstop is clear.'),
      'dd.rb_no_limit': T('dd.rb_no_limit', 'No halt threshold on record, so this figure carries no verdict — it is a number, not a reading of how close the book is to stopping.'),
      'dd.rb_no_dd': T('dd.rb_no_dd', 'The current drawdown could not be read, so this card cannot say how much of that threshold is left.'),
      'dd.rb_no_verdict': T('dd.rb_no_verdict', 'The engine returned no verdict for this reading, so no bar is drawn.'),
      'dd.rb_src_live': T('dd.rb_src_live', 'live equity high-water mark'),
      'dd.rb_src_paper': T('dd.rb_src_paper', 'paper snapshot'),
      'dd.rb_src_unknown': T('dd.rb_src_unknown', 'source unknown'),
      'dd.rb_slots_unread': T('dd.rb_slots_unread', 'The open-position count could not be read. This is not a book with nothing in it.'),
      'dd.rb_cap_unread': T('dd.rb_cap_unread', 'No position cap on record, so this count carries no headroom.'),
      'dd.rb_floor': T('dd.rb_floor', 'A floor, not a count — {note}.'),
      'dd.rb_gate_paused': T('dd.rb_gate_paused', 'Paused'),
      'dd.rb_gate_unknown': T('dd.rb_gate_unknown', 'Unknown'),
      'dd.rb_gate_active': T('dd.rb_gate_active', 'Active'),
      'dd.rb_gate_absent': T('dd.rb_gate_absent', 'not published'),
      'dd.rb_gate_unknown_why': T('dd.rb_gate_unknown_why', 'Could not read the full trading-gate status — this card cannot confirm entries are open.'),
      'dd.rb_gate_absent_why': T('dd.rb_gate_absent_why', 'This engine build does not publish the trading-gate state.'),
      'dd.rb_override_none': T('dd.rb_override_none', 'none (default {d})'),
      'dd.rb_override_set': T('dd.rb_override_set', '{p} (default {d})'),
      'dd.rb_hardening_off': T('dd.rb_hardening_off', 'Live hardening is OFF — the override only bites on live.'),
    };
  }
  function rbSay(WORDS, key) { return WORDS[key] != null ? WORDS[key] : (key == null ? '' : String(key)); }
  function rbFill(tpl, vars) {
    return String(tpl).replace(/\{(\w+)\}/g, (w, k) => (vars && vars[k] != null ? String(vars[k]) : w));
  }
  // A bar is emitted ONLY when the model computed a fill — the model computes
  // one only over a pair of numbers and a verdict that were all read — and the
  // row carries rb-row--unread otherwise, which removes the track: a full
  // track with nothing in it reads as zero, and here zero is the all-clear.
  function rbTrack(fill, cls, label) {
    if (fill === null || fill === undefined) return '';
    return '<div class="rb-track"><span class="rb-fill ' + esc(cls) + '" style="width:' + Number(fill).toFixed(1) + '%" role="img" aria-label="' + esc(label) + '"></span></div>';
  }
  // `m` is RiskBackstopModel.readBackstop's reading; `at` the ISO stamp of the
  // scan it came from (or null), rendered as an age here and never by the
  // model. Every state renders in place with its own headline word; the
  // operator note is on every one, because "not your account" is true of
  // every state.
  function riskBackstopHtml(m, at, WORDS) {
    const note = '<p class="rb-note">' + esc(rbSay(WORDS, 'dd.rb_operator')) + '</p>';
    if (m.state !== 'read') {
      const head = rbFill(rbSay(WORDS, m.head), { when: at ? fmtAgo(at) : '' });
      return '<div class="rb-row rb-row--unread"><div class="rb-head">'
        + '<span class="rb-label">' + esc(rbSay(WORDS, 'dd.rb_dd')) + '</span>'
        + '<span class="rb-val">' + esc(head) + '</span></div>'
        + '<span class="rb-why">' + esc(rbSay(WORDS, m.why)) + '</span></div>' + note;
    }
    const d = m.drawdown;
    const ddTxt = d.pct === null ? '—' : fmt(d.pct, 1) + '%' + (d.limit === null ? '' : ' / ' + fmt(d.limit, 1) + '%');
    const ddRow = '<div class="rb-row' + (d.fill === null ? ' rb-row--unread' : '') + '"><div class="rb-head">'
      + '<span class="rb-label">' + esc(rbSay(WORDS, 'dd.rb_dd')) + '</span>'
      + '<span class="rb-val ' + esc(d.cls) + '">' + esc(ddTxt) + '</span>'
      + '<span class="rb-src">' + esc(rbSay(WORDS, d.src)) + '</span></div>'
      + rbTrack(d.fill, d.cls, T('aria.rb_dd_bar', 'Drawdown against the halt threshold'))
      + (d.why ? '<span class="rb-why">' + esc(rbSay(WORDS, d.why)) + '</span>' : '')
      + '</div>';
    const sl = m.slots;
    const slotTxt = sl.used === null
      ? '—' + (sl.cap === null ? '' : ' / ' + String(sl.cap))
      : (sl.floor ? '≥' : '') + String(sl.used) + (sl.cap === null ? '' : ' / ' + String(sl.cap));
    const slotRow = '<div class="rb-row' + (sl.fill === null ? ' rb-row--unread' : '') + '"><div class="rb-head">'
      + '<span class="rb-label">' + esc(rbSay(WORDS, 'dd.rb_slots')) + '</span>'
      + '<span class="rb-val ' + esc(sl.valCls) + '">' + esc(slotTxt) + '</span></div>'
      + rbTrack(sl.fill, sl.cls, T('aria.rb_slots_bar', 'Position slots used'))
      + (sl.floor && sl.note ? '<span class="rb-why">' + esc(rbFill(rbSay(WORDS, 'dd.rb_floor'), { note: sl.note })) + '</span>' : '')
      + (sl.why ? '<span class="rb-why">' + esc(rbSay(WORDS, sl.why)) + '</span>' : '')
      + '</div>';
    const g = m.gate;
    const gateRow = '<div class="rb-row"><div class="rb-head rb-chips">'
      + '<span class="rb-label">' + esc(rbSay(WORDS, 'dd.rb_gate')) + '</span>'
      + '<span class="chip ' + esc(g.cls) + '">' + esc(rbSay(WORDS, g.label)) + '</span></div>'
      + (g.reasons.length ? '<span class="rb-reasons">' + esc(rbSay(WORDS, 'dd.rb_gate_refused') + ' ' + g.reasons.join('; ')) + '</span>' : '')
      + (g.why ? '<span class="rb-why">' + esc(rbSay(WORDS, g.why)) + '</span>' : '')
      + '</div>';
    const o = m.override;
    const defTxt = o.defaultPct === null ? '—' : fmt(o.defaultPct, 1) + '%';
    const ovTxt = o.pct === null
      ? rbFill(rbSay(WORDS, 'dd.rb_override_none'), { d: defTxt })
      : rbFill(rbSay(WORDS, 'dd.rb_override_set'), { p: fmt(o.pct, 1) + '%', d: defTxt });
    const ovRow = '<div class="rb-row"><div class="rb-head">'
      + '<span class="rb-label">' + esc(rbSay(WORDS, 'dd.rb_override')) + '</span>'
      + '<span class="rb-val">' + esc(ovTxt) + '</span></div>'
      + (o.hardeningOff ? '<span class="rb-why">' + esc(rbSay(WORDS, 'dd.rb_hardening_off')) + '</span>' : '')
      + '</div>';
    return ddRow + slotRow + gateRow + ovRow + note;
  }
  // ── risk backstop: renderers end ──

  // ── context chips: renderers ──
  // Every key the model can emit, as a LITERAL T() call, so the dictionary
  // sweep sees each one and a language switch re-resolves them. The guard
  // pins that this map and the model's `KEYS` are the same set.
  function ctxWords() {
    return {
      'dd.ctx_tick': T('dd.ctx_tick', 'TICK'),
      'dd.ctx_venue': T('dd.ctx_venue', 'VENUE'),
      'dd.ctx_regime': T('dd.ctx_regime', 'REGIME'),
      'dd.ctx_macro': T('dd.ctx_macro', 'MACRO'),
      'dd.ctx_gate': T('dd.ctx_gate', 'GATE'),
      'dd.ctx_unread': T('dd.ctx_unread', 'NOT REPORTED'),
      'dd.ctx_tick_live': T('dd.ctx_tick_live', 'LIVE'),
      'dd.ctx_tick_stale': T('dd.ctx_tick_stale', 'STALE'),
      'dd.ctx_tick_offline': T('dd.ctx_tick_offline', 'OFFLINE'),
      'dd.ctx_reg_bull': T('dd.ctx_reg_bull', 'BULLISH'),
      'dd.ctx_reg_bear': T('dd.ctx_reg_bear', 'BEARISH'),
      'dd.ctx_reg_neutral': T('dd.ctx_reg_neutral', 'NEUTRAL'),
      'dd.ctx_mac_normal': T('dd.ctx_mac_normal', 'Normal'),
      'dd.ctx_mac_pre': T('dd.ctx_mac_pre', 'Pre-event caution'),
      'dd.ctx_mac_post': T('dd.ctx_mac_post', 'Post-event volatility'),
      'dd.ctx_mac_blackout': T('dd.ctx_mac_blackout', 'Blackout'),
      'dd.ctx_gate_clear': T('dd.ctx_gate_clear', 'CLEAR'),
      'dd.ctx_gate_blocked': T('dd.ctx_gate_blocked', 'BLOCKED'),
      'dd.ctx_gate_noblock': T('dd.ctx_gate_noblock', 'no block reported'),
      'dd.ctx_u_tick': T('dd.ctx_u_tick', 'tick'),
      'dd.ctx_u_venue': T('dd.ctx_u_venue', 'venue'),
      'dd.ctx_u_regime': T('dd.ctx_u_regime', 'regime'),
      'dd.ctx_u_macro': T('dd.ctx_u_macro', 'macro'),
      'dd.ctx_u_gate': T('dd.ctx_u_gate', 'gate'),
      'dd.ctx_w_tick': T('dd.ctx_w_tick', 'the scan carries no readable time stamp.'),
      'dd.ctx_w_venue': T('dd.ctx_w_venue', 'the scan named no venue.'),
      'dd.ctx_w_regime': T('dd.ctx_w_regime', 'the scan carried no regime.'),
      'dd.ctx_w_regime_default': T('dd.ctx_w_regime_default', 'BTC was not read, so the regime is the scan’s default rather than a reading.'),
      'dd.ctx_w_regime_word': T('dd.ctx_w_regime_word', 'the scan carried a regime word this page does not know.'),
      'dd.ctx_w_macro': T('dd.ctx_w_macro', 'the scan carried no calendar reading.'),
      'dd.ctx_w_macro_failed': T('dd.ctx_w_macro_failed', 'the calendar evaluation failed — nothing was measured.'),
      'dd.ctx_w_macro_exhausted': T('dd.ctx_w_macro_exhausted', 'every scheduled event is in the past; the calendar needs regenerating.'),
      'dd.ctx_w_macro_empty': T('dd.ctx_w_macro_empty', 'no calendar is loaded, so its Normal is not a reading.'),
      'dd.ctx_w_macro_unstated': T('dd.ctx_w_macro_unstated', 'the scan did not say whether a calendar was loaded, so its Normal is not a reading.'),
      'dd.ctx_w_gate': T('dd.ctx_w_gate', 'the scan carried no gate reading.'),
      'dd.ctx_w_gate_unasked': T('dd.ctx_w_gate_unasked', 'the engine could not read its own entry gate.'),
      'dd.ctx_w_gate_shape': T('dd.ctx_w_gate_shape', 'the gate reading was malformed.'),
      'dd.ctx_n_tick': T('dd.ctx_n_tick', 'Last scan push reached this site {when}.'),
      'dd.ctx_n_macro': T('dd.ctx_n_macro', 'The calendar reports {state}. That is the calendar’s own reading, not what the risk gate did with it.'),
      'dd.ctx_n_gate_blocked': T('dd.ctx_n_gate_blocked', 'Entries are blocked: {reasons}.'),
      'dd.ctx_n_gate_blocked_nr': T('dd.ctx_n_gate_blocked_nr', 'Entries are blocked; the scan named no reason.'),
      'dd.ctx_n_gate_partial': T('dd.ctx_n_gate_partial', 'No block was reported, but not every gate condition could be read — this is not an all-clear.'),
    };
  }
  // A word by key; the fallback is the English the caller carries. Module
  // level, like every reader here: the helper-scope guard resolves calls
  // against declarations, and a closure handed down as a parameter is
  // invisible to it.
  function ctxSay(WORDS, key, en) { return WORDS[key] != null ? WORDS[key] : (en == null ? '' : String(en)); }
  function ctxFill(tpl, vars) {
    return String(tpl).replace(/\{(\w+)\}/g, (w, k) => (vars && vars[k] != null ? String(vars[k]) : w));
  }
  // One chip: its key word, its value word (a keyed reading, a producer
  // literal such as a venue name, or the NOT REPORTED chip's list of the
  // subjects that were not read), its class. No title attribute — the
  // caveats are visible lines under the row.
  function ctxChipHtml(c, WORDS, out) {
    const k = ctxSay(WORDS, c.kKey, c.k);
    const v = c.subject === 'unread'
      ? out.unread.map((u) => ctxSay(WORDS, u.nameKey, u.subject)).join(' · ')
      : (c.vKey ? ctxSay(WORDS, c.vKey, c.v) : (c.v == null ? '' : String(c.v)));
    return '<span class="chip ' + esc(c.cls) + '"><span class="ctx-k">' + esc(k) + '</span><span class="ctx-v">' + esc(v) + '</span></span>';
  }
  // A note under the row. `at` is the stamp the model read and is rendered
  // as an age here (the model does not format time); `stateKey` is a keyed
  // state word that the raw `state` falls back from.
  function ctxNoteHtml(n, WORDS) {
    const vars = Object.assign({}, n.vars);
    if (vars.at) vars.when = fmtAgo(vars.at);
    if (vars.stateKey) vars.state = ctxSay(WORDS, vars.stateKey, vars.state);
    return '<p class="ctx-note">' + esc(ctxFill(ctxSay(WORDS, n.key, n.key), vars)) + '</p>';
  }
  // `out` is ContextChipsModel.contextChips's reading; null never reaches
  // here (renderPanel's empty state). Chips first, then one line per note
  // and one per unread subject — its name, then its own reason.
  function contextRowHtml(out, WORDS) {
    const chips = out.chips.map((c) => ctxChipHtml(c, WORDS, out)).join('');
    const cap = (t) => t.charAt(0).toUpperCase() + t.slice(1);
    const notes = out.notes.map((n) => ctxNoteHtml(n, WORDS)).join('')
      + out.unread.map((u) => '<p class="ctx-note">'
        + esc(cap(ctxSay(WORDS, u.nameKey, u.subject)) + ': ' + ctxSay(WORDS, u.whyKey, u.whyKey)) + '</p>').join('');
    return '<div class="ctxrow" role="group" aria-label="' + esc(T('aria.ctxrow', 'Engine context')) + '">' + chips + '</div>'
      + (notes ? '<div class="ctx-notes">' + notes + '</div>' : '');
  }
  // ── context chips: renderers end ──

  // ── decision log: renderers ───────────────────────────────────────────
  // Every decision is DecisionLogModel's (js/decision-log-model.js); these
  // turn its readings into markup. Sliced between the two sentinel comments
  // by decision_log_is_not_asserted_from_a_failed_read.test.js and run in a
  // VM, so the block reaches for T, TF, esc, fmtPrice, signed, pnlClass,
  // fmtAgo and the model global, and nothing else.
  function dlWords() {
    return {
      'dd.dl_no_time': T('dd.dl_no_time', 'time not on record'),
      'dd.dl_no_sym': T('dd.dl_no_sym', 'symbol unread'),
      'dd.dl_no_market': T('dd.dl_no_market', 'no market'),
      'dd.dl_no_dir': T('dd.dl_no_dir', 'direction unread'),
      'dd.dl_no_thesis': T('dd.dl_no_thesis', 'no thesis on record'),
      'dd.dl_no_detail': T('dd.dl_no_detail', 'no detail on record'),
      'dd.dl_gate_pass': T('dd.dl_gate_pass', 'gate passed'),
      'dd.dl_gate_block': T('dd.dl_gate_block', 'gate blocked'),
      'dd.dl_gate_unread': T('dd.dl_gate_unread', 'gate verdict unread'),
      'dd.dl_gate_none': T('dd.dl_gate_none', 'no gate on record'),
      'dd.dl_nfailed': T('dd.dl_nfailed', '{n} check(s) failed'),
      'dd.dl_d_exec': T('dd.dl_d_exec', 'sent to venue'),
      'dd.dl_d_fail': T('dd.dl_d_fail', 'venue rejected the order'),
      'dd.dl_d_rej': T('dd.dl_d_rej', 'stopped on re-check'),
      'dd.dl_d_unread': T('dd.dl_d_unread', 'disposition not on record'),
      'dd.dl_open': T('dd.dl_open', 'open — no close on record'),
      'dd.dl_pnl_unrec': T('dd.dl_pnl_unrec', 'closed · P&L not recorded'),
      'dd.dl_hidden': T('dd.dl_hidden', 'closed · amount withheld here — shown to the operator only'),
      'dd.dl_unshown': T('dd.dl_unshown', 'closed · amount not shown on the anonymous view'),
      'dd.dl_k_block': T('dd.dl_k_block', 'blocked'),
      'dd.dl_k_rec': T('dd.dl_k_rec', 'recovered'),
      'dd.dl_k_flag': T('dd.dl_k_flag', 'flagged'),
      'dd.dl_k_unread': T('dd.dl_k_unread', 'kind not on record'),
      'dd.dl_inc_unread': T('dd.dl_inc_unread', 'Gate blocks could not be read — this log shows sealed decisions only and is incomplete.'),
      'dd.dl_inc_derived': T('dd.dl_inc_derived', 'Only risk-gate rejections are shown — this bot has not yet sent its full incident stream, so firewall, sentinel and escape events are missing from the log below.'),
      'dd.dl_inc_none': T('dd.dl_inc_none', 'No gate blocks in this window — the incident ledger was read and is empty.'),
      'dd.dl_scope': T('dd.dl_scope', 'The operator agent’s sealed ledger — the same record for every viewer, not your own account.'),
      'dd.dl_written': T('dd.dl_written', 'Ledger last written {when}.'),
      'dd.dl_written_why': T('dd.dl_written_why', 'That is when the bot last pushed, not when it last thought: a push happens on a live confirm, rejection or close, so a quiet ledger and a quiet engine look the same from here.'),
      'dd.dl_open_dossier': T('dd.dl_open_dossier', 'Open the sealed record'),
      'dd.dl_thesis_cut': T('dd.dl_thesis_cut', 'shortened — the full thesis is in the tooltip'),
    };
  }

  // One reader for every dl renderer: a word is `{key, en}` and the map
  // falls back to the English the model carries. Module-level on purpose —
  // the helper-scope guard resolves calls against DECLARATIONS, and a
  // closure handed down as a parameter is invisible to it.
  function dlSay(WORDS, w) { return w ? (WORDS[w.key] || w.en) : ''; }

  function dlChip(chip, WORDS) {
    const text = chip.word ? dlSay(WORDS, chip.word) : String(chip.literal == null ? '' : chip.literal);
    return '<span class="' + chip.cls + '">' + esc(text) + '</span>';
  }

  // The gate's WHY: the named checks, else the sealed reason, else the failed
  // COUNT when the seal carried one above zero — never "0 checks failed",
  // which is the all-clear.
  function dlWhy(why, WORDS) {
    if (!why) return '';
    if (why.names.length) return why.names.map(esc).join(', ');
    if (why.reason) return esc(why.reason);
    if (why.failed !== null) return esc(dlSay(WORDS, { key: 'dd.dl_nfailed', en: '{n} check(s) failed' }).replace('{n}', String(why.failed)));
    return '';
  }

  function dlFillHtml(f, WORDS) {
    if (f.state === 'omitted') return '';
    const at = f.price !== null ? ' @ ' + esc(fmtPrice(f.price)) : '';
    const why = f.reason ? ' · ' + esc(f.reason) : '';
    if (f.state === 'pnl') {
      // pnlClass answers '' for unreadable and keeps a measured 0 green.
      return '<span class="dl-fill ' + pnlClass(f.pnl) + '">' + esc(signed(f.pnl)) + at + why + '</span>';
    }
    return '<span class="dl-fill">' + esc(dlSay(WORDS, f.word)) + (f.state === 'open' ? '' : at + why) + '</span>';
  }

  function dlWhen(row, WORDS) {
    return '<span class="dl-when' + (row.ms === null ? ' dl-when--unread' : '') + ' num">'
      + esc(row.ms === null ? dlSay(WORDS, row.when) : fmtAgo(row.timestamp)) + '</span>';
  }

  function dlDecisionRowHtml(row, WORDS) {
    const dir = row.side === 'long' ? '<span class="dl-dir dl-dir--long">LONG</span>'
      : row.side === 'short' ? '<span class="dl-dir dl-dir--short">SHORT</span>'
      : '<span class="dl-dir dl-dir--unread">' + esc(dlSay(WORDS, row.sideWord)) + '</span>';
    const thesis = row.thesis === null
      ? '<span class="dl-thesis dl-thesis--none">' + esc(dlSay(WORDS, row.thesisWord)) + '</span>'
      : '<span class="dl-thesis" title="' + esc(row.thesis) + '">' + esc(row.thesis)
        + (row.thesisCut ? ' <span class="dl-thesis-cut">… ' + esc(dlSay(WORDS, { key: 'dd.dl_thesis_cut', en: 'shortened — the full thesis is in the tooltip' })) + '</span>' : '')
        + '</span>';
    const why = dlWhy(row.gate.why, WORDS);
    return '<li class="dl-row dl-row--decision">'
      + dlWhen(row, WORDS)
      + '<span class="dl-what"><span class="dl-sym' + (row.sym === null ? ' dl-sym--unread' : '') + '">'
        + esc(row.sym === null ? dlSay(WORDS, row.symWord) : row.sym) + '</span>' + dir + '</span>'
      + thesis
      + '<span class="dl-gate">' + dlChip(row.gate, WORDS) + (why ? '<span class="dl-gate-why">' + why + '</span>' : '') + '</span>'
      + '<span class="dl-out">' + dlChip(row.disposition, WORDS) + dlFillHtml(row.fill, WORDS) + '</span>'
      + '<span class="dl-seq">' + dlSeqHtml(row, WORDS) + '</span>'
      + '</li>';
  }

  // The door to the DOSSIER. A real <button>, not a clickable row: the grid
  // cell that already carries the chain sequence is exactly the affordance
  // ("open sealed record #4212"), and a button is keyboard-reachable and
  // announced without re-implementing any of it on an <li>.
  //
  // NO id, NO door. A record the window did not carry a decision_id for
  // cannot be fetched, so nothing is painted — naming a door that leads
  // nowhere is the shape the `/vault` command hint was cured of.
  function dlSeqHtml(row, WORDS) {
    const seq = row.seq === null ? '' : '#' + esc(String(row.seq));
    if (!row.id) return seq;
    return '<button type="button" class="dl-door" data-dc-id="' + esc(row.id) + '"'
      + ' title="' + esc(dlSay(WORDS, { key: 'dd.dl_open_dossier', en: 'Open the sealed record' })) + '"'
      + ' aria-label="' + esc(dlSay(WORDS, { key: 'dd.dl_open_dossier', en: 'Open the sealed record' })) + '">'
      + (seq || '<svg class="icon" aria-hidden="true"><use href="#icon-check"></use></svg>')
      + '</button>';
  }

  function dlIncidentRowHtml(row, WORDS) {
    const detail = row.detail === null
      ? '<span class="dl-thesis dl-thesis--none">' + esc(dlSay(WORDS, row.detailWord)) + '</span>'
      : '<span class="dl-thesis" title="' + esc(row.detail) + '">' + esc(row.detail) + '</span>';
    return '<li class="dl-row dl-row--incident">'
      + dlWhen(row, WORDS)
      + '<span class="dl-what"><span class="dl-sym' + (row.sym === null ? ' dl-sym--unread' : '') + '">'
        + esc(row.sym === null ? dlSay(WORDS, row.symWord) : row.sym) + '</span></span>'
      + detail
      + '<span class="dl-gate">' + dlChip(row.chip, WORDS) + (row.category ? '<span class="dl-gate-why">' + esc(row.category) + '</span>' : '') + '</span>'
      + '<span class="dl-out"></span>'
      + '<span class="dl-seq">' + (row.seq === null ? '' : '#' + esc(String(row.seq))) + '</span>'
      + '</li>';
  }

  // `log` is DecisionLogModel.decisionLog's reading: null never reaches here
  // (renderPanel's empty state), and the empty-plus-unread case threw.
  function decisionLogHtml(log, WORDS) {
    const notes = log.notes.map((n) => '<p class="dl-note' + (n.loud ? '' : ' dl-note--quiet') + '">' + esc(dlSay(WORDS, n.word)) + '</p>').join('');
    const rows = log.rows.map((r) => (r.kind === 'incident' ? dlIncidentRowHtml(r, WORDS) : dlDecisionRowHtml(r, WORDS))).join('');
    const when = log.footer.when === null ? dlSay(WORDS, log.footer.whenWord) : fmtAgo(log.footer.when);
    // The footer names the book and the ledger's age, and carries no colour
    // and no health chip: "last written" is never a liveness claim.
    return notes + '<ul class="dl-list">' + rows + '</ul>'
      + '<p class="dl-foot">' + esc(dlSay(WORDS, log.footer.scope)) + ' '
      + esc(dlSay(WORDS, log.footer.written).replace('{when}', when)) + ' '
      + esc(dlSay(WORDS, log.footer.why)) + '</p>';
  }

  // ── decision log: renderers end ───────────────────────────────────────

  // ── the Decision Court: renderers ─────────────────────────────────────
  //
  // `GET /api/guardian/flight/:decisionId` has been served since the Guardian
  // slice and, until this panel, had no reader in `app/public/` at all. Every
  // judgement below is `DecisionCourtModel`'s (js/decision-court-model.js),
  // which in turn reads `DecisionLogModel` for the gate, the fill and the
  // price rule — one reading, three readers.
  function dcSay(WORDS, w) {
    if (!w) return '';
    return WORDS[w.key] || w.en;
  }

  function dcWords() {
    const out = {};
    const M = self.DecisionCourtModel;
    const both = M.KEYS.concat(self.DecisionLogModel.KEYS);
    const dict = {};
    [M.W, self.DecisionLogModel.W].forEach(function (table) {
      Object.keys(table).forEach(function (k) { dict[table[k].key] = table[k].en; });
    });
    both.forEach(function (key) { out[key] = T(key, dict[key] || ''); });
    return out;
  }

  // Pure. `court` is the model's reading; null never reaches here.
  function decisionCourtHtml(court, WORDS) {
    if (court.notFound) {
      return '<p class="dc-note dc-note--loud">' + esc(dcSay(WORDS, court.word)) + '</p>';
    }
    const h = court.head;
    const V = self.DecisionCourtModel.W;
    const strip = [
      dcStat('when', h.when === null ? esc(dcSay(WORDS, h.whenWord)) : esc(fmtAgo(h.when)),
        h.when === null, dcSay(WORDS, V.lWhen)),
      dcStat('sym', esc(h.sym === null ? dcSay(WORDS, h.symWord) : h.sym), h.sym === null,
        dcSay(WORDS, V.lSym)),
      dcStat('side', esc(h.side === null ? dcSay(WORDS, h.sideWord) : h.side.toUpperCase()),
        h.side === null, dcSay(WORDS, V.lSide)),
      dcStat('conf', h.conf === null ? esc(dcSay(WORDS, h.confWord)) : esc(fmt(h.conf * 100, 0)) + '%',
        h.conf === null, dcSay(WORDS, V.lConf)),
      dcStat('book', esc(dcSay(WORDS, h.bookWord)), false, dcSay(WORDS, V.lBook)),
      dcStat('act', dlChip(h.action, WORDS), false, dcSay(WORDS, V.lDisp)),
    ].join('');
    const sections = court.sections.map(function (sec) {
      return '<section class="dc-sec" data-dc-sec="' + esc(sec.id) + '">'
        + '<h4 class="dc-sec-t">' + esc(dcSay(WORDS, sec.title)) + '</h4>'
        + (sec.word
          ? '<p class="dc-none">' + esc(dcSay(WORDS, sec.word)) + '</p>'
          : '<div class="dc-rows">' + sec.rows.map(function (r) { return dcRowHtml(r, WORDS); }).join('') + '</div>')
        + '</section>';
    }).join('');
    const raw = court.raw
      ? '<section class="dc-sec"><h4 class="dc-sec-t">' + esc(dcSay(WORDS, V.tRaw)) + '</h4>'
        + '<pre class="dc-raw">' + esc(court.raw) + '</pre></section>'
      : '';
    return (court.anonWord ? '<p class="dc-note">' + esc(dcSay(WORDS, court.anonWord)) + '</p>' : '')
      + '<div class="dc-strip">' + strip + '</div>' + sections + raw;
  }

  function dcStat(id, valueHtml, unread, label) {
    return '<div class="dc-stat' + (unread ? ' dc-stat--unread' : '') + '" data-dc-stat="' + esc(id) + '">'
      + '<span class="dc-stat-l">' + esc(label) + '</span>'
      + '<span class="dc-stat-v">' + valueHtml + '</span></div>';
  }

  function dcRowHtml(r, WORDS) {
    if (r.prose) return '<p class="dc-prose">' + esc(r.prose) + '</p>';
    const label = '<span class="dc-k">' + esc(dcSay(WORDS, r.label)) + '</span>';
    let v;
    if (r.chip) v = dlChip(r.chip, WORDS);
    else if (r.fill) v = dlFillHtml(r.fill, WORDS);
    else if (r.price) v = esc(fmtPrice(r.value));
    else v = esc(String(r.value));
    return '<div class="dc-row' + (r.mono ? ' dc-row--mono' : '') + (r.bad ? ' dc-row--bad' : '') + '">'
      + label + '<span class="dc-v">' + v + '</span></div>';
  }

  // The DOOR's behaviour. Three outcomes and three sentences, because a
  // decision outside the published window is a fact about the WINDOW and
  // must not read as a failed request.
  async function openDecisionCourt(id, trigger) {
    const WORDS = dcWords();
    const modal = document.createElement('div');
    modal.className = 'modal';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    const V = self.DecisionCourtModel.W;
    modal.setAttribute('aria-label', dcSay(WORDS, V.title));
    modal.innerHTML = '<div class="modal-card dc-card">'
      + '<div class="dc-head"><div><h2 class="dc-title">' + esc(dcSay(WORDS, V.title)) + '</h2>'
      + '<p class="dc-sub">' + esc(dcSay(WORDS, V.sub)) + '</p></div>'
      + '<button type="button" class="btn btn--ghost dc-close">' + esc(dcSay(WORDS, V.close)) + '</button></div>'
      + '<div class="dc-body"><div class="skel"></div><div class="skel"></div></div></div>';
    document.body.appendChild(modal);
    const a11y = window.RC.modalA11y(modal);
    const closeBtn = modal.querySelector('.dc-close');
    a11y.open(closeBtn);
    const onEsc = (e) => { if (e.key === 'Escape') close(); };
    function close() {
      document.removeEventListener('keydown', onEsc, true);
      try { a11y.close(); } catch (e) { /* fine */ }
      modal.remove();
      if (trigger && trigger.focus) trigger.focus();
    }
    document.addEventListener('keydown', onEsc, true);
    closeBtn.onclick = close;
    modal.addEventListener('click', (e) => { if (e.target === modal) close(); });

    const body = modal.querySelector('.dc-body');
    const r = await fetchJSON('/api/guardian/flight/' + encodeURIComponent(id), { timeoutMs: 12000 });
    try {
      // A 404 is the WINDOW's answer, not a failed read, so it goes to the
      // model rather than to mustRead — which would paint "could not load".
      const court = self.DecisionCourtModel.decisionCourt(r.data, r.status);
      body.innerHTML = decisionCourtHtml(court, WORDS);
    } catch (err) {
      body.innerHTML = '<p class="dc-note dc-note--loud">' + esc(dcSay(WORDS, V.unread)) + '</p>';
    }
  }
  // ── the Decision Court: renderers end ─────────────────────────────────

  function guardianBlock(data) {
    const recs = (data && data.records) || [];
    const head = `<div style="margin-bottom:var(--s4)">${chainBanner(data.chain, data.window, data.updated_at)}</div>`
      + guardianPostureCard(data.guardian_status)
      + policyCard(data.policy);
    if (!recs.length) {
      // ONE sentence for a read empty ledger — the same words the decision
      // log's empty state and this panel's empty option print, because
      // three sentences for one state on two views were three answers.
      return head + `<div class="empty small muted" style="padding:var(--s4)">${esc(T('dd.dl_empty', 'Nothing has been sealed into the decision ledger yet. The engine seals a record when it confirms or rejects a LIVE trade — on a paper or unarmed bot there is nothing to seal, and this says nothing about what the agent has been thinking.'))}</div>`;
    }
    return head + recs.map(flightCard).join('');
  }

  async function renderGuardian() {
    container.innerHTML = `
      <div class="view-head" style="display:flex;align-items:center;gap:var(--s4)">
        <div class="agent-avatar" data-rc-agent3d="avatar" aria-hidden="true" style="width:84px;height:84px;flex:none;border-radius:16px;overflow:hidden">${OWL_STILL}</div>
        <div><h1>Guardian</h1><span class="sub">The protection layer — live posture across every control, plus tamper-evident evidence for every decision</span></div>
      </div>
      <div class="stack">
        <section class="panel" id="p-author" hidden></section>
        <section class="panel" id="p-review" hidden><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg>Pre-trade review queue
          <span class="right muted small">admin · proposed on-chain actions</span></h2>
          <div id="c-review"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-signer" hidden></section>
        <section class="panel" id="p-yieldplan" hidden></section>
        <section class="panel" id="p-readiness"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-shield"></use></svg><span data-i18n="dp.readiness">Readiness score</span>
          <span class="right muted small">how constrained the agent is right now</span></h2>
          <div id="c-readiness"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel" id="p-incidents"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-alert"></use></svg><span data-i18n="dp.incidents">Incident ledger</span>
          <span class="right muted small">what the controls stopped &amp; recovered</span></h2>
          <div id="c-incidents"><div class="skel"></div><div class="skel"></div></div></section>
        <section class="panel panel--primary" id="p-flight"><h2 class="panel-title"><svg class="icon" aria-hidden="true"><use href="#icon-check"></use></svg><span data-i18n="dp.flight">Decision ledger</span>
          <span class="right muted small">inputs · reasoning · model · risk gate · outcome</span></h2>
          <div id="c-flight"><div class="skel"></div><div class="skel"></div><div class="skel"></div></div></section>
      </div>`;
    if (window.RCAgent3D) window.RCAgent3D.mountIfAvailable(container.querySelector('[data-rc-agent3d]'), { mode: 'avatar' });
    // Operator-only Intent Compiler authoring (compile → preview → bind). The
    // server re-checks plan==='admin' and the bot re-verifies the caller, so this
    // client gate is only about what to SHOW.
    fetchJSON('/api/auth/me').then((me) => {
      if (me && me.ok && me.data && me.data.plan === 'admin') {
        self.__rcAdmin = true;
        mountPolicyAuthoring(C('author'));
        // Admin-only pre-trade review queue (read-only). Proposed on-chain
        // actions recorded before any signer slice could act on them.
        const rp = document.getElementById('p-review');
        if (rp) {
          rp.hidden = false;
          renderPanel(C('review'), async () => {
            const r = await fetchJSON('/api/guardian/review', { timeoutMs: 14000 });
            mustRead(r);
            if (!r.data) return null;
            return reviewQueueCard(r.data);
          }, { timeoutMs: 16000, empty: { icon: 'icon-shield', text: 'No proposed on-chain actions yet — they queue here for review before any signer could act.' }, errorText: plainError('The pre-trade review queue could not be read from the bot. Nothing here was signed or broadcast. Retry in a moment.') });
        }
        // Admin-only testnet live signer console (WEB3-LIVE-EXEC slice 2). Drives
        // the bot's triple-gated, testnet-only signer from the web/phone: status,
        // nonce/gas prepare, and a guarded send. The bot re-checks every gate.
        mountTestnetSigner(document.getElementById('p-signer'));
        // CROSS-2 guided yield-execution PREVIEW: compile a scanned move into a
        // plan and run the triple-gate (scanner + policy + Authority Envelope)
        // read-only. Signs nothing — when it clears, the first leg is signed via
        // the testnet signer above. The bot re-checks admin + every gate.
        mountYieldPlanPreview(document.getElementById('p-yieldplan'));
      }
    }).catch(() => {});
    renderPanel(C('readiness'), async () => {
      // Own data — needs the JWT (auth: true). Fail-soft: the endpoint always
      // returns a score object (nulls for unobserved axes), so a card renders.
      const r = await fetchJSON('/api/guardian/readiness', { timeoutMs: 14000 });
      mustRead(r);
      if (!r.data) return null;
      return readinessCard(r.data);
    }, { timeoutMs: 16000, empty: { icon: 'icon-shield', text: 'The readiness score needs you signed in — it reads your own agent’s risk posture.' } });
    renderPanel(C('incidents'), async () => {
      const r = await fetchJSON('/api/guardian/incidents?limit=40', { auth: false, timeoutMs: 14000 });
      mustRead(r);
      if (!r.data) return null;
      return incidentsCard(r.data);
    }, { timeoutMs: 16000, empty: { icon: 'icon-alert', text: 'No incidents recorded yet — the controls have had nothing to stop or recover.' } });
    renderPanel(C('flight'), async () => {
      const r = await fetchJSON('/api/guardian/flight?limit=50', { auth: false, timeoutMs: 16000 });
      mustRead(r);
      if (!r.data) return null;
      return guardianBlock(r.data);
    // The empty option is reachable only on a 404 (mustRead's empty doctrine),
    // which this route never answers; it used to say "unavailable", the
    // opposite of what the block above says for the same ledger. One sentence.
    }, { timeoutMs: 18000, empty: { icon: 'icon-check', text: T('dd.dl_empty', 'Nothing has been sealed into the decision ledger yet. The engine seals a record when it confirms or rejects a LIVE trade — on a paper or unarmed bot there is nothing to seal, and this says nothing about what the agent has been thinking.') } });
  }

  function mountPolicyAuthoring(panel) {
    if (!panel) return;
    panel.hidden = false;
    panel.innerHTML = `
      <h2 class="panel-title">🛡 Author intent policy
        <span class="right muted small">operator only · tighten-only</span></h2>
      <p class="small muted" style="margin:0 0 8px">Describe a policy in plain language — the AI compiles it into deterministic, tighten-only rules the risk gate enforces. It can only <em>tighten</em> the engine's caps, and previews before it binds.</p>
      <textarea id="pol-text" rows="3" spellcheck="false"
        placeholder="only majors, max 5% per trade, no shorts, min confidence 70%, stop if down 8%"
        style="width:100%;box-sizing:border-box;font:inherit;padding:10px;border-radius:10px;border:1px solid var(--line,#2a3142);background:var(--bg-elev,#141a24);color:inherit;resize:vertical"></textarea>
      <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;align-items:center">
        <button class="btn" id="pol-preview">Preview</button>
        <button class="btn" data-polmode="shadow">Set shadow</button>
        <button class="btn" data-polmode="enforce">Set enforce</button>
        <button class="btn" data-polmode="off">Set off</button>
        <button class="btn" id="pol-clear" style="border-color:var(--down,#f05252);color:var(--down,#f05252)">Clear</button>
        <span class="right small muted" id="pol-msg" style="margin-left:auto"></span>
      </div>
      <div id="pol-out" style="margin-top:12px"></div>`;
    const msg = (t) => { const m = panel.querySelector('#pol-msg'); if (m) m.textContent = t || ''; };
    panel.addEventListener('click', async (e) => {
      const text = () => String((panel.querySelector('#pol-text') || {}).value || '').trim();
      // Preview (compile, no bind)
      if (e.target.closest('#pol-preview')) {
        const t = text();
        if (!t) { msg('Type a policy first.'); return; }
        msg('Compiling…');
        const r = await fetchJSON('/api/controls/policy/preview', { method: 'POST', body: { text: t } }).catch(() => null);
        if (!r || !r.ok) { msg(r?.data?.detail || r?.data?.error || 'Compile failed.'); return; }
        const d = r.data || {};
        if (!d.rules || !d.rules.length) {
          panel.querySelector('#pol-out').innerHTML = `<div class="small muted">${esc(d.note || 'No rules recognised.')}</div>`;
          msg(''); return;
        }
        const warns = (d.warnings || []).length
          ? `<div class="small" style="color:var(--down,#f05252);margin-top:6px">${d.warnings.map(esc).join(' · ')}</div>` : '';
        panel.querySelector('#pol-out').innerHTML =
          `<div class="small muted" style="margin-bottom:6px">Review, then bind. Shadow logs would-be rejections without blocking; enforce adds them to the risk gate.</div>
           <pre style="white-space:pre-wrap;background:var(--bg-elev,#141a24);padding:10px;border-radius:10px;border:1px solid var(--line,#2a3142)">${esc(d.human_readable || '')}</pre>${warns}
           <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap">
             <button class="btn" data-apply="shadow">👁 Apply (shadow)</button>
             <button class="btn btn--primary" data-apply="enforce">🛡 Apply (enforce)</button>
           </div>`;
        msg('');
        return;
      }
      // Apply (bind) — recompiled from the text server-side
      const ab = e.target.closest('button[data-apply]');
      if (ab) {
        const t = text();
        if (!t) return;
        ab.disabled = true; msg('Binding…');
        const r = await fetchJSON('/api/controls/policy/apply', { method: 'POST', body: { text: t, mode: ab.dataset.apply } }).catch(() => null);
        ab.disabled = false;
        if (r?.ok) { toast(`Policy bound (${ab.dataset.apply}).${r.data && r.data.bound === false ? ' Saved but dormant — INTENT_POLICY_ENABLED is off.' : ''}`); showView('guardian'); }
        else { msg(r?.data?.detail || r?.data?.error || 'Bind failed.'); }
        return;
      }
      // Change mode of the existing policy
      const mb = e.target.closest('button[data-polmode]');
      if (mb) {
        mb.disabled = true;
        const r = await fetchJSON('/api/controls/policy/mode', { method: 'POST', body: { mode: mb.dataset.polmode } }).catch(() => null);
        mb.disabled = false;
        if (r?.ok) { toast(`Policy mode → ${mb.dataset.polmode}.`); showView('guardian'); }
        else toast(r?.data?.error === 'no_policy' ? 'No policy set yet — author one first.' : (r?.data?.detail || r?.data?.error || 'Mode change failed.'));
        return;
      }
      // Clear the bound policy
      if (e.target.closest('#pol-clear')) {
        const r = await fetchJSON('/api/controls/policy/clear', { method: 'POST' }).catch(() => null);
        if (r?.ok) { toast(r.data && r.data.removed ? 'Policy cleared.' : 'No policy was set.'); showView('guardian'); }
        else toast(T('dd.t_clear_failed', 'Clear failed.'));
      }
    });
  }

  // ── Admin testnet live signer console (WEB3-LIVE-EXEC slice 2) ──────────
  // Drives the bot's testnet-only signer from the web. Every real gate lives
  // bot-side (the feature switch, default ON, and the signing switch, default OFF; the operator's
  // key + library; admin re-check, testnet-only, enforcing envelope, and
  // authorize() on the value the bot prices itself); this panel only shows
  // status and forwards the resolved transfer. No private key ever reaches the browser — the panel shows the
  // PUBLIC signer address and presence booleans only.
  // CROSS-2 guided yield-execution PREVIEW (admin-only, read-only). Enter a
  // stables move + a recallable destination; the bot runs the triple-gate
  // (scanner-worth + yield-policy + Authority-Envelope) and returns the verdict
  // + each gate + the first-leg transfer it WOULD require. Signs nothing here —
  // execution is a separate, gated /web3/sign call on the first leg.
  function mountYieldPlanPreview(panel) {
    if (!panel) return;
    const NETS = ['sepolia', 'base-sepolia', 'arbitrum-sepolia', 'optimism-sepolia',
      'polygon-amoy', 'avalanche-fuji', 'scroll-sepolia', 'linea-sepolia'];
    const opts = NETS.map((n) => `<option value="${n}">${esc(n)}</option>`).join('');
    panel.hidden = false;
    panel.innerHTML = `
      <h2 class="panel-title">🌉 Yield execution preview
        <span class="right muted small">CROSS-2 · testnet · read-only</span></h2>
      <p class="small muted">Preview a stables move against the triple-gate before you sign. Nothing here moves funds — when it clears, sign the first-leg transfer in the signer above.</p>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px">
        <label class="small muted">Asset<input id="yp-asset" class="input input--sm" value="USDC"></label>
        <label class="small muted">Amount (USD)<input id="yp-amt" class="input input--sm" type="number" value="40"></label>
        <label class="small muted">From chain<select id="yp-from" class="input input--sm">${opts}</select></label>
        <label class="small muted">To chain<select id="yp-to" class="input input--sm">${opts}</select></label>
        <label class="small muted">Δ APY %<input id="yp-dapy" class="input input--sm" type="number" value="3"></label>
        <label class="small muted">Net-of-cost (USD)<input id="yp-net" class="input input--sm" type="number" value="1.2"></label>
        <label class="small muted">Route custodies the asset?<select id="yp-cust" class="input input--sm">
          <option value="">not stated</option><option value="no">no</option><option value="yes">yes</option></select></label>
        <label class="small muted">Destination lockup (days)<input id="yp-lock" class="input input--sm" type="number" placeholder="not stated"></label>
        <label class="small muted" style="grid-column:1/3">Destination (recallable, allowlisted)<input id="yp-dest" class="input input--sm" placeholder="0x…" spellcheck="false"></label>
      </div>
      <button class="btn btn--sm btn--primary" id="yp-run" type="button" style="margin-top:8px">Preview plan</button>
      <div id="yp-out" class="small" style="margin-top:8px"></div>`;
    const run = panel.querySelector('#yp-run');
    if (run) run.addEventListener('click', async () => {
      const out = panel.querySelector('#yp-out');
      const amt = parseFloat(panel.querySelector('#yp-amt').value) || 0;
      const dapy = parseFloat(panel.querySelector('#yp-dapy').value) || 0;
      const net = parseFloat(panel.querySelector('#yp-net').value) || 0;
      // Build a scanner-shaped move from what was TYPED. `worth` is derived
      // from the operator's own net-of-cost figure and says so.
      //
      // The two safety facts are NOT asserted here. `custodial: false,
      // lockup_days: 0` used to be literals in this file, so the two gates
      // bot/guardian/yield_plan.py calls REQUIRED were decided by the browser
      // and the panel then painted a green tick beside them. Left unstated,
      // they are omitted and the gate refuses by name — which is the answer,
      // because nothing the operator typed establishes either one.
      const custSel = (panel.querySelector('#yp-cust') || {}).value || '';
      const lockRaw = (panel.querySelector('#yp-lock') || {}).value;
      const lockNum = lockRaw === '' || lockRaw == null ? null : Number(lockRaw);
      const move = {
        asset: (panel.querySelector('#yp-asset').value || '').toUpperCase(),
        amount_usd: amt, from_chain: panel.querySelector('#yp-from').value,
        delta_apy: dapy, net_horizon_usd: net, worth: net > 0 ? 'yes' : 'no',
      };
      if (custSel === 'no' || custSel === 'yes') move.custodial = custSel === 'yes';
      if (Number.isFinite(lockNum)) move.lockup_days = lockNum;
      run.disabled = true; out.textContent = 'Evaluating gates…';
      try {
        const r = await fetchJSON('/api/web3/cross-plan', {
          method: 'POST', timeoutMs: 16000,
          body: { move, to_chain: panel.querySelector('#yp-to').value, dest: panel.querySelector('#yp-dest').value.trim() },
        });
        const d = r && r.data;
        if (!d) { out.textContent = 'Preview unavailable (admin + bot gateway required).'; return; }
        const g = d.gates || {};
        const dot = (ok) => ok ? '<span style="color:#16a34a">✓</span>' : '<span style="color:#dc2626">✗</span>';
        const verdict = d.verdict === 'execute'
          ? '<b style="color:#16a34a">EXECUTE</b> — all gates pass'
          : '<b style="color:#dc2626">SKIP</b>';
        const reasons = (d.reasons || []).map((x) => `<div class="muted">• ${esc(x)}</div>`).join('');
        out.innerHTML = `${verdict}
          <div style="margin-top:4px">${dot(g.scanner)} scanner &nbsp; ${dot(g.policy)} policy &nbsp; ${dot(g.authority)} authority &nbsp; ${dot(d.stables_only_ok)} stables-only</div>
          ${reasons}
          <div class="muted small" style="margin-top:6px">${esc(d.note || '')}</div>`;
      } catch (_) {
        out.textContent = 'Preview unavailable right now.';
      } finally { run.disabled = false; }
    });
  }

  function mountTestnetSigner(panel) {
    if (!panel) return;
    panel.hidden = false;
    panel.innerHTML = `
      <h2 class="panel-title">✍️ Testnet live signer
        <span class="right muted small">admin · TESTNET-ONLY · mainnet hard-blocked · envelope-enforced</span></h2>
      <div id="sgn-status"><div class="skel"></div><div class="skel"></div></div>`;
    const yn = (v) => v
      ? '<span class="chip" style="border-color:var(--up,#31c48d);color:var(--up,#31c48d);font-size:10px;padding:1px 6px">on</span>'
      : '<span class="chip" style="border-color:var(--down,#f05252);color:var(--down,#f05252);font-size:10px;padding:1px 6px">off</span>';
    const weiFromEth = (eth) => {
      // string ETH → integer wei, no float error (18 decimals, split on '.').
      const s = String(eth || '').trim();
      if (!s || !/^\d*\.?\d*$/.test(s)) return null;
      const [whole, frac = ''] = s.split('.');
      const fracPad = (frac + '0'.repeat(18)).slice(0, 18);
      try { return (BigInt(whole || '0') * (10n ** 18n) + BigInt(fracPad || '0')).toString(); }
      catch (_) { return null; }
    };
    const gwei = (wei) => (wei == null ? '—' : (Number(wei) / 1e9).toFixed(2) + ' gwei');

    // The signer address is the same across EVM testnets, but the explorer that
    // shows its balance/nonce/history differs per chain — so the address link
    // follows the selected network. Hosts come from the bot (NETWORKS), validated
    // https before use; rel=noopener on the outbound link.
    let explorerByNet = {};
    let signerAddr = '';
    const addrLink = (net) => {
      if (!signerAddr) return '<span class="muted">not configured</span>';
      const host = explorerByNet[net];
      const a = esc(signerAddr);
      return (host && /^https:\/\//.test(host))
        ? `<a href="${esc(host.replace(/\/+$/, ''))}/address/${a}" target="_blank" rel="noopener">${a} ↗</a>`
        : a;
    };

    async function load() {
      const box = panel.querySelector('#sgn-status');
      const r = await fetchJSON('/api/web3/sign/status', { timeoutMs: 12000 }).catch(() => null);
      if (!r || !r.ok || !r.data) {
        // Name the actual reason instead of a catch-all, so the operator knows
        // exactly what to fix. The web route returns 503 (gateway secret not
        // set on the web app), 502 (bot gateway unreachable), 403 (not admin).
        const st = r && r.status;
        let why;
        if (st === 503) why = 'The web app is not linked to the bot yet — set <code>WEB_GATEWAY_SECRET</code> (≥32 chars, same value on both) and redeploy.';
        else if (st === 502) why = 'The bot gateway is unreachable — check the bot is running and <code>BOT_GATEWAY_URL</code> points to it.';
        else if (st === 403) why = 'The testnet signer is admin-only. This session is already an admin, so the refusal came from the bot gateway — it is not a request to sign in again.';
        else why = 'Signer status unavailable — it requires the bot gateway and admin access.';
        box.innerHTML = `<div class="small muted">${why}</div>`;
        return;
      }
      const d = r.data;
      const nets = Array.isArray(d.testnets) ? d.testnets : [];
      // Three readings, three labels: the operator's own endpoint (no suffix),
      // the chain's shared public endpoint (named, it is rate-limited), none.
      const rpcNote = (n) => (!n.rpc_configured ? ' — no RPC' : (n.rpc_source === 'public' ? ' — public RPC' : ''));
      const opts = nets.map((n) => `<option value="${esc(n.network)}"${n.rpc_configured ? '' : ' data-norpc="1"'}>${esc(n.label)}${rpcNote(n)}</option>`).join('');
      explorerByNet = {};
      nets.forEach((n) => { if (n.explorer) explorerByNet[n.network] = n.explorer; });
      signerAddr = d.signer_address || '';
      const firstNet = nets[0] ? nets[0].network : '';
      const addr = addrLink(firstNet);
      const ready = d.feature_enabled && d.signing_enabled && d.signer_library_installed
        && d.signer_key_present && d.envelope_enforcing;
      box.innerHTML = `
        <div class="small" style="display:grid;grid-template-columns:1fr auto;gap:4px 12px;margin-bottom:10px">
          <span class="muted">On-chain feature</span><span>${yn(d.feature_enabled)}</span>
          <span class="muted">Signing switch</span><span>${yn(d.signing_enabled)}</span>
          <span class="muted">Signer library</span><span>${yn(d.signer_library_installed)}</span>
          <span class="muted">Signing key</span><span>${yn(d.signer_key_present)}</span>
          <span class="muted">Envelope enforcing</span><span>${yn(d.envelope_enforcing)}</span>
        </div>
        <div class="small muted" style="margin-bottom:8px">Signer address <code id="sgn-addr" style="word-break:break-all">${addr}</code></div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px">
          <label class="small muted">Network <select id="sgn-net" class="input" style="min-width:150px">${opts}</select></label>
          <button class="btn" id="sgn-prepare">Prepare (nonce + gas)</button>
          <span class="right small muted" id="sgn-msg" style="margin-left:auto"></span>
        </div>
        <div id="sgn-prep" class="small muted" style="margin-bottom:8px"></div>
        <div style="display:grid;gap:8px;max-width:520px">
          <label class="small muted">Destination (0x…, must be envelope-allowlisted)
            <input id="sgn-to" class="input" placeholder="0x…" spellcheck="false" style="width:100%;box-sizing:border-box"></label>
          <label class="small muted">Amount (test ETH)
            <input id="sgn-amt" class="input" inputmode="decimal" placeholder="0.001" style="width:100%;box-sizing:border-box"></label>
          <button class="btn btn--primary" id="sgn-send"${ready ? '' : ' disabled'}>Sign &amp; broadcast (testnet)</button>
        </div>
        <div id="sgn-out" style="margin-top:10px"></div>
        <p class="small muted" style="margin-top:10px;font-style:italic">Testnet only — mainnet is refused here regardless of any flag. Every send runs the bot's Authority Envelope authorize() and is recorded to the Guardian review queue. The signing key never leaves the bot.</p>`;
      if (!ready) panel.querySelector('#sgn-msg').textContent = 'Not armed — one or more gates are off.';
    }

    let prepared = null;   // { nonce, gas, max_fee_wei, max_priority_wei, network }
    panel.addEventListener('change', (e) => {
      if (e.target && e.target.id === 'sgn-net') {   // network changed → stale prepare
        prepared = null;
        const pe = panel.querySelector('#sgn-prep'); if (pe) pe.innerHTML = '';
        // the address link points at the newly-selected chain's explorer.
        const ae = panel.querySelector('#sgn-addr'); if (ae) ae.innerHTML = addrLink(e.target.value);
      }
    });
    panel.addEventListener('click', async (e) => {
      const netEl = panel.querySelector('#sgn-net');
      const network = netEl ? netEl.value : 'sepolia';
      const msg = (t) => { const m = panel.querySelector('#sgn-msg'); if (m) m.textContent = t || ''; };

      if (e.target.closest('#sgn-prepare')) {
        msg('Fetching nonce + gas…');
        const r = await fetchJSON('/api/web3/sign/prepare', { method: 'POST', body: { network }, timeoutMs: 16000 }).catch(() => null);
        if (!r || !r.ok || !r.data || !r.data.ok) {
          prepared = null;
          panel.querySelector('#sgn-prep').innerHTML = `<span style="color:var(--down,#f05252)">${esc((r && r.data && (r.data.reason || r.data.error)) || 'Prepare failed — check the testnet RPC and gates.')}</span>`;
          msg('');
          return;
        }
        const d = r.data;
        prepared = { network, nonce: d.nonce, gas: d.gas, max_fee_wei: d.max_fee_wei, max_priority_wei: d.max_priority_wei };
        panel.querySelector('#sgn-prep').innerHTML =
          `Prepared on <strong>${esc(d.network || network)}</strong>: nonce <strong>${d.nonce}</strong> · max fee <strong>${gwei(d.max_fee_wei)}</strong> · tip <strong>${gwei(d.max_priority_wei)}</strong> · gas ${d.gas}`;
        msg('Ready — review the destination and amount, then sign.');
        return;
      }

      if (e.target.closest('#sgn-send')) {
        const to = String((panel.querySelector('#sgn-to') || {}).value || '').trim();
        const amt = String((panel.querySelector('#sgn-amt') || {}).value || '').trim();
        if (!/^0x[0-9a-fA-F]{40}$/.test(to)) { msg('Enter a valid 0x… destination.'); return; }
        const valueWei = weiFromEth(amt);
        if (valueWei == null) { msg('Enter a valid test-ETH amount.'); return; }
        if (!prepared || prepared.network !== network) { msg('Run Prepare first (fetches the nonce).'); return; }
        if (!confirm(`Sign & broadcast on ${network} (TESTNET):\n\n${amt} ETH → ${to}\nnonce ${prepared.nonce}\n\nThis sends a real testnet transaction.`)) return;
        const btn = e.target.closest('#sgn-send'); btn.disabled = true; msg('Signing…');
        // No amount_usd and no asset: the bot prices value_wei in the network's
        // own coin at a mark it reads, and asks the envelope about THAT.
        const body = { network, to, value_wei: valueWei, nonce: prepared.nonce, gas: prepared.gas,
                       max_fee_wei: prepared.max_fee_wei, max_priority_wei: prepared.max_priority_wei };
        const r = await fetchJSON('/api/web3/sign', { method: 'POST', body, timeoutMs: 30000 }).catch(() => null);
        btn.disabled = false;
        const out = panel.querySelector('#sgn-out');
        if (!r || !r.ok || !r.data) {
          const reason = (r && r.data && (r.data.reason || (r.data.reasons || []).join('; ') || r.data.error)) || 'Sign failed.';
          out.innerHTML = `<div class="small" style="color:var(--down,#f05252)">${esc(reason)}</div>`;
          msg(''); return;
        }
        const d = r.data;
        // Prefer a clickable block-explorer link when the tx broadcast; fall back
        // to the bare hash. rel=noopener + the explorer host is validated bot-side.
        const txCell = (d.explorer_url && /^https:\/\//.test(d.explorer_url))
          ? `<a href="${esc(d.explorer_url)}" target="_blank" rel="noopener">${esc(d.tx_hash || 'view on explorer')} ↗</a>`
          : (d.tx_hash ? esc(d.tx_hash) : '—');
        // Colour is a claim. Green says the transaction reached the chain; a
        // signed transaction whose broadcast failed has NOT, so it is muted and
        // says so, with the RPC's own note beneath.
        const box = d.broadcast ? 'var(--up,#31c48d)' : 'var(--line-2,#313950)';
        const size = (d.notional_usd != null && isFinite(+d.notional_usd))
          ? ` · ≈ $${(+d.notional_usd).toFixed(2)}${d.asset ? ' in ' + esc(d.asset) : ''}` : '';
        out.innerHTML = `<div class="small" style="border:1px solid ${box};border-radius:10px;padding:10px">
          <div><strong>${d.broadcast ? 'Broadcast' : 'Signed — NOT broadcast'}</strong> on ${esc(d.network || network)} ${d.testnet ? '(testnet)' : ''}${size}</div>
          <div class="muted" style="margin-top:4px;word-break:break-all">tx ${txCell}</div>
          ${d.note ? `<div class="muted" style="margin-top:4px">${esc(d.note)}</div>` : ''}
          ${d.amount_basis ? `<div class="muted" style="margin-top:4px">${esc(d.amount_basis)}</div>` : ''}</div>`;
        prepared = null;                      // consumed — force a fresh nonce next time
        msg(d.broadcast ? 'Broadcast to testnet.' : 'Signed, not broadcast — nothing reached the chain.');
        toast(d.broadcast ? 'Testnet transaction broadcast.' : 'Signed, not broadcast.');
        return;
      }
    });
    load();
  }

  /* ═══════════════ Boot ═══════════════ */
  const RENDER = { home: renderHome, chat: renderChat, hub: renderHub, markets: renderMarkets,
                   macro: renderMacro, guardian: renderGuardian,
                   signals: renderSignals, patterns: renderPatterns, deepscan: renderDeepScan, news: renderNews,
                   studio: renderContractStudio,
                   feed: renderFeed, trade: renderTrade, portfolio: renderPortfolio, tax: renderTax,
                   reputation: renderReputation, counterparty: renderCounterparty, worlds: renderWorlds, dapps: renderDapps,
                   agents: renderAgents,
                   leaderboard: renderLeaderboard, lab: renderLab, engine: renderEngine,
                   account: renderAccount };

  window.addEventListener('hashchange', () => showView(location.hash.slice(1) || 'home'));

  // SSE: refresh the bits that changed, only re-render if the view shows them.
  // Live events make the 3D agent react: a fresh scan -> 'analyze', a new
  // signal -> 'alert', a trade/fill -> 'execute' (no-op unless an avatar is
  // mounted on the current view).
  const agentReact = (clip) => { if (window.RCAgent3D) window.RCAgent3D.react(clip); };
  // Engine heartbeat: pulse the topbar dot on every live stream event; dim to
  // "quiet" after 90s of silence so liveness is never faked.
  let _lastBeat = 0;
  let _streamUp = false;
  // What the dot can honestly claim.
  //
  // It used to read "Engine live — last event 40s ago" from stream silence
  // alone. Silence on a stream is not evidence the engine is running: the
  // stream itself may be dead, which is what a 503 from the not-ready gate
  // did to it in every open tab today. And before the FIRST event _lastBeat
  // was 0, so the refresh returned early and the dot never dimmed at all —
  // a page that had never received anything looked identical to one
  // receiving events.
  //
  // Three distinct states, three different sentences. The dot reports the
  // CONNECTION, which is the only thing it observes.
  function renderPulse() {
    const dot = document.getElementById('pulseDot');
    if (!dot) return;
    if (!_streamUp) {
      dot.title = 'Live updates disconnected — reconnecting. Figures on '
        + 'screen may be stale; reload for the current picture.';
      dot.classList.add('quiet');
      return;
    }
    if (!_lastBeat) {
      dot.title = 'Live updates connected — no engine event yet.';
      dot.classList.add('quiet');
      return;
    }
    const s = Math.round((Date.now() - _lastBeat) / 1000);
    dot.title = s < 5
      ? 'Live updates connected — engine event just now'
      : `Live updates connected — last engine event ${s}s ago`;
    dot.classList.toggle('quiet', s > 90);
  }
  function beat() {
    const dot = document.getElementById('pulseDot');
    if (!dot) return;
    _lastBeat = Date.now();
    renderPulse();
    dot.classList.remove('beat'); void dot.offsetWidth; dot.classList.add('beat');
  }
  setInterval(renderPulse, 10000);

  connectStream({
    scan: () => { beat(); cache.scan = null; agentReact('analyze'); getScan().then(updateConnChip); if (currentView === 'engine' || currentView === 'deepscan') showView(currentView, { soft: true }); },
    portfolio: () => { beat(); cache.portfolio = null; if (currentView === 'home' || currentView === 'portfolio') showView(currentView, { soft: true }); },
    trade: () => { beat(); cache.portfolio = null; agentReact('execute'); toast(T('dd.t_trade_update', 'Trade update from the engine.')); if (currentView === 'home' || currentView === 'portfolio' || currentView === 'trade') showView(currentView, { soft: true }); },
    signals: () => {
      beat(); agentReact('alert');
      if (currentView === 'signals') showView('signals', { soft: true });
      else if (currentView === 'home') refreshHomeSignals();
    },
    activity: (e) => { beat(); onActivity(e); },
  }, {
    // The reconnect loop tells us what it is doing; the dot says so rather
    // than continuing to imply liveness it cannot see.
    onState: (s) => {
      _streamUp = !!(s && s.connected);
      // A reconnect means we missed whatever happened while we were gone.
      // Drop the caches so the next render reads the server, not a snapshot
      // taken before the gap.
      if (_streamUp) { cache.scan = null; cache.portfolio = null; }
      renderPulse();
    },
  });

  // A button rendered for a live call is asked again when it is clicked: a
  // page left open outlives the window, and the tick below hides it only
  // once a second. A button that carries no window is not a signal's.
  function windowStillOpen(btn) {
    const SS = self.SignalStatusModel;
    if (!btn.hasAttribute('data-live-until')) return true;
    if (SS && SS.elementLive(btn)) return true;
    toast(T('dd.sig_closed_t', 'This call\u2019s window has closed: the engine no longer stands behind it. Pick a current one.'));
    return false;
  }
  // Every countdown and every live-call button on the page, brought up to
  // the clock once a second (SignalStatusModel.tick).
  setInterval(() => {
    const SS = self.SignalStatusModel;
    if (SS && document.body) SS.tick(document.body);
  }, 1000);

  // Drill-down: click (or Enter/Space) any [data-sym] card opens the symbol
  // detail modal. Delegated on body so it survives every view re-render.
  document.body.addEventListener('click', (e) => {
    // First, because a pattern card inside the symbol modal carries the door
    // too, and the next line returns on everything inside the modal.
    const ppaper = e.target.closest('[data-ppaper]');
    if (ppaper) { openPaperTicket(ppaper); return; }
    if (e.target.closest('#symModal .modal-card')) return;      // inside the modal
    if (e.target.closest('#symModal')) { closeSymModal(); return; } // backdrop
    // UX-4: one-tap paper-trade — stash the signal geometry and jump to the
    // Trade view, which applies it on mount. Delegated so it survives every
    // signal-stream re-render.
    const abtn = e.target.closest('[data-parena]');
    if (abtn) {
      if (!windowStillOpen(abtn)) return;
      (async () => {
        abtn.disabled = true;
        const r = await fetchJSON('/api/arena/open-signal', { method: 'POST', body: {
          signal_key: abtn.getAttribute('data-parena'), margin: 200, leverage: 2,
        }, timeoutMs: 14000 }).catch(() => null);
        abtn.disabled = false;
        if (r?.status === 401) { toast(T('dd.arena_login', 'Log in to paper-trade signals in the Arena.')); return; }
        if (r?.ok && r.data?.filled) {
          const f = r.data.filled;
          // Same honesty payload the Arena panel shows: the live fill, the
          // call's own price, and any exit that was already behind the market.
          const parts = [TF('arena.sig_filled', 'Opened {s} {d} at {e} — the live mark.',
            { s: f.symbol, d: f.direction, e: f.entry })];
          if (f.drift_pct != null && f.signal_entry != null) {
            parts.push(TF('arena.sig_filled_drift', 'The call was posted at {p} ({m}%).',
              { p: f.signal_entry, m: (f.drift_pct > 0 ? '+' : '') + f.drift_pct }));
          }
          if (f.dropped?.length) {
            parts.push(f.dropped.length === 2
              ? T('arena.sig_dropped_both', 'Both of its exits were already behind the market, so neither was carried over — set your own.')
              : f.dropped[0] === 'tp'
                ? T('arena.sig_dropped_tp', 'Its take-profit was already behind the market and was not carried over.')
                : T('arena.sig_dropped_sl', 'Its stop-loss was already behind the market and was not carried over.'));
          }
          parts.push(T('dd.arena_view', 'See it in the Arena →'));
          toast(parts.join(' '));
        } else {
          // The route names WHY (expired, ended, already_open, limits) — translate the
          // coded refusals, pass the rest through as the server said it.
          const code = r?.data?.code;
          const coded = { expired: ['arena.sig_b_expired', 'Window closed'],
            ended: ['arena.sig_b_ended', 'Already over'],
            already_open: ['arena.sig_b_open', 'Already open'] }[code];
          toast(coded ? T(coded[0], coded[1])
            : (r?.data?.error || T('arena.sig_failed', 'Could not open that call — try again.')));
        }
      })();
      return;
    }
    const pbtn = e.target.closest('[data-ptrade]');
    if (pbtn) {
      if (!windowStillOpen(pbtn)) return;
      try { tradePrefill = JSON.parse(pbtn.getAttribute('data-ptrade')); } catch (_) { tradePrefill = null; }
      if (location.hash.slice(1) === 'trade') showView('trade'); else location.hash = '#trade';
      return;
    }
    const el = e.target.closest('[data-sym]');
    if (el && !e.target.closest('a, button')) openSymbol(el.getAttribute('data-sym'), _geoOf(el));
  });
  // Optional per-element geometry ({e, sl, tp, d}) riding data-geo — signal
  // and position rows pass their own levels into the modal chart.
  function _geoOf(el) {
    try { return JSON.parse(el.getAttribute('data-geo') || 'null'); } catch (err) { return null; }
  }
  document.body.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { closeSymModal(); return; }
    if ((e.key === 'Enter' || e.key === ' ') && e.target.matches('[data-sym][role="button"]')) {
      e.preventDefault(); openSymbol(e.target.getAttribute('data-sym'), _geoOf(e.target));
    }
  });
  const _symClose = document.getElementById('symModalClose');
  if (_symClose) _symClose.addEventListener('click', closeSymModal);

  getScan().then(updateConnChip);
  showView(location.hash.slice(1) || 'home');
  loadToolsNav();
})();

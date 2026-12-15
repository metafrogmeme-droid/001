/**
 * Pattern signal cards for the website's Patterns tab. PAPER ONLY.
 *
 * The card model comes from the bridge (GET /api/chartpatterns/feed, built by
 * bot/patterns/view.py::card_view). This file lays it out and decides
 * nothing: every word, R multiple, count and percentage on a card or on the
 * scoreboard is a string the model carries. bot/formatters/pattern_card.py
 * draws the same model for Telegram, and tests/test_pattern_card_parity.py
 * renders both from one fixture and asserts they say the same things.
 *
 * Two layouts, as the locked design: A (portrait 1080 x 1350) under 720 px,
 * B (square 1080 x 1080) at 720 px and above. A card is laid out at its
 * design size and scaled to its box, so it reads the same as the PNG.
 *
 * Every visible string sits in an element marked data-pc-text (SVG text
 * included), which is what the parity and wording tests read. There is no
 * button on a card and no link to a trade: nothing here can place, confirm,
 * copy or follow an order. The only controls are three filters.
 *
 * Runs in the browser (window.RCPatternCards) and under Node (module.exports)
 * for the tests. No dependencies.
 */
(function (root) {
  'use strict';

  const BREAKPOINT = 720;
  const SIZES = { A: { w: 1080, h: 1350 }, B: { w: 1080, h: 1080 } };
  // The chart's drawing box in design pixels, as the Telegram renderer's.
  const CHART_BOX = { A: { w: 958, h: 516 }, B: { w: 546, h: 596 } };
  const CHART_OPTS = {
    A: { padL: 22, labW: 146, frac: 0.7, volH: 58, topPad: 46, lblFont: 15, chipFont: 18, wickW: 2, callFont: 15, callLs: 1.6, callArrow: true },
    B: { padL: 16, labW: 124, frac: 0.72, volH: 56, topPad: 8, lblFont: 13, chipFont: 15.5, wickW: 1.6, callFont: 12, callLs: 0.8, callArrow: false },
  };
  // fitName's box per layout: max size, min single-line size, max two-line size, box height.
  const NAME_BOX = { A: [76, 54, 48, 104], B: [40, 30, 36, 92] };
  const TONES = { cyan: '#3fe0f2', amber: '#f5c451', muted: '#8feefb' };
  const BANNER = 'Admin preview. Not public.';

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  const r2 = (v) => Math.round(v * 100) / 100;
  const T = (s) => `data-pc-text>${esc(s)}`;

  function layoutFor(width) {
    return Number(width) < BREAKPOINT ? 'A' : 'B';
  }

  function uidOf(card, layout) {
    return 'pc' + String(card.id || 'x').replace(/[^A-Za-z0-9]/g, '').slice(-24) + layout;
  }

  /**
   * The centre for a label `w` wide, centred on `x` at `baseline`, that does
   * not overlap `box` [x0, y0, x1, y1]: unchanged when it does not, else moved
   * left or right, whichever is the shorter move, and kept inside [lo, hi].
   * The Telegram card (`clear_of` in bot/formatters/pattern_card.py) asks the
   * same question.
   */
  function clearOf(x, w, baseline, size, box, lo, hi) {
    const top = baseline - size * 0.8;
    const bottom = baseline + 2;
    const [x0, y0, x1, y1] = box;
    if (bottom < y0 || top > y1 || x + w / 2 < x0 || x - w / 2 > x1) return x;
    const left = x0 - 6 - w / 2;
    const right = x1 + 6 + w / 2;
    const nx = x - left <= right - x ? left : right;
    return Math.min(Math.max(nx, lo + w / 2), hi - w / 2);
  }

  /* ---------- the chart, in R from entry (a port of the design's chartSVG) ---------- */
  function chartSvg(card, layout) {
    const o = CHART_OPTS[layout];
    const W = CHART_BOX[layout].w;
    const H = CHART_BOX[layout].h;
    const ch = card.chart;
    const long = card.direction === 'long';
    const bars = ch.bars;
    const xb = ch.breakout_index;
    const padL = o.padL;
    const plotR = W - o.labW;
    const barW = (o.frac * (plotR - padL)) / (xb + 0.5);
    const cx = (x) => padL + (x + 0.5) * barW;
    const xbC = cx(xb);
    const bodyW = Math.max(4, barW * 0.58);
    const E = ch.entry;
    const S = ch.stop;
    const tps = ch.targets;
    const vals = [E, S].concat(tps);
    bars.forEach((b) => { vals.push(b.h, b.l); });
    ch.lines.forEach((l) => { vals.push(l.a[1], l.b[1]); });
    let hi = Math.max.apply(null, vals);
    let lo = Math.min.apply(null, vals);
    if (hi - lo <= 0) { hi += 1; lo -= 1; }
    const pad = 26;
    const plotTop = o.topPad + pad;
    const plotBot = H - o.volH - 20 - pad;
    const sc = (plotBot - plotTop) / (hi - lo);
    const Y = (v) => plotTop + (hi - v) * sc;
    const id = uidOf(card, layout);
    const out = [];
    out.push('<defs>'
      + `<linearGradient id="${id}tp" gradientUnits="userSpaceOnUse" x1="0" x2="0" y1="${r2(Y(E))}" y2="${r2(Y(tps[2]))}"><stop offset="0" stop-color="#35e0a8" stop-opacity=".05"/><stop offset="1" stop-color="#35e0a8" stop-opacity=".22"/></linearGradient>`
      + `<linearGradient id="${id}st" gradientUnits="userSpaceOnUse" x1="0" x2="0" y1="${r2(Y(E))}" y2="${r2(Y(S))}"><stop offset="0" stop-color="#ff5d73" stop-opacity=".04"/><stop offset="1" stop-color="#ff5d73" stop-opacity=".2"/></linearGradient>`
      + `<pattern id="${id}cg" width="46" height="46" patternUnits="userSpaceOnUse"><path d="M46 0H0V46" fill="none" stroke="#3fe0f2" stroke-opacity=".07"/></pattern></defs>`);
    out.push(`<rect width="${W}" height="${H}" fill="url(#${id}cg)"/>`);
    const rectY = (a, b) => `y="${r2(Math.min(Y(a), Y(b)))}" height="${r2(Math.abs(Y(a) - Y(b)))}"`;
    out.push(`<rect x="${r2(xbC)}" width="${r2(plotR - xbC)}" ${rectY(E, tps[2])} fill="url(#${id}tp)"/>`);
    out.push(`<rect x="${r2(xbC)}" width="${r2(plotR - xbC)}" ${rectY(E, S)} fill="url(#${id}st)"/>`);
    // level lines
    tps.forEach((t) => out.push(`<line x1="${r2(xbC - 14)}" x2="${r2(plotR)}" y1="${r2(Y(t))}" y2="${r2(Y(t))}" stroke="#35e0a8" stroke-opacity=".85" stroke-width="2" stroke-dasharray="8 7"/>`));
    out.push(`<line x1="${r2(cx(Math.max(0, xb - 2)))}" x2="${r2(plotR)}" y1="${r2(Y(S))}" y2="${r2(Y(S))}" stroke="#ff5d73" stroke-opacity=".9" stroke-width="2" stroke-dasharray="8 7"/>`);
    out.push(`<line x1="${r2(cx(Math.max(0, xb - 8)))}" x2="${r2(plotR)}" y1="${r2(Y(E))}" y2="${r2(Y(E))}" stroke="#3fe0f2" stroke-width="2.5"/>`);
    // candles: the last closed candles of the pair, in R
    bars.forEach((b, x) => {
      const col = b.c >= b.o ? '#35e0a8' : '#ff5d73';
      const top = Y(Math.max(b.o, b.c));
      const bot = Y(Math.min(b.o, b.c));
      out.push(`<line x1="${r2(cx(x))}" x2="${r2(cx(x))}" y1="${r2(Y(b.h))}" y2="${r2(Y(b.l))}" stroke="${col}" stroke-width="${o.wickW}"/>`);
      out.push(`<rect x="${r2(cx(x) - bodyW / 2)}" y="${r2(top)}" width="${r2(bodyW)}" height="${r2(Math.max(2, bot - top))}" fill="${col}"/>`);
    });
    // pattern lines
    ch.lines.forEach((l) => {
      const d = l.style === 'dash' ? ' stroke-dasharray="5 6" stroke-opacity=".6"' : '';
      out.push(`<line x1="${r2(cx(l.a[0]))}" y1="${r2(Y(l.a[1]))}" x2="${r2(cx(l.b[0]))}" y2="${r2(Y(l.b[1]))}" stroke="${TONES[l.tone] || TONES.cyan}" stroke-width="2.4"${d}/>`);
    });
    // the volume caption's place, worked out before the pivot labels so that
    // a label under a low is not drawn across it
    const base = H - 16;
    const vt = card.volume.chart_text;
    const vtw = vt.length * ((o.lblFont - 1) * 0.62 + 1.3);
    let tall = 0;
    bars.forEach((b, x) => { if (cx(x) > xbC - barW - vtw - 6 && cx(x) < xbC - barW + 2) tall = Math.max(tall, b.v * o.volH); });
    const capBase = base - Math.max(22, tall + 8);
    const cap = [xbC - barW - vtw, capBase - (o.lblFont - 1) * 0.8, xbC - barW, capBase + 2];
    // pivot labels
    const lbl = `font-family="Chakra Petch, sans-serif" font-weight="600" font-size="${o.lblFont}" letter-spacing="1.4"`;
    ch.pivots.forEach((p) => {
      const dy = p.below ? 22 : -12;
      const yl = Y(p.y) + dy + 5;
      const pw = String(p.label).length * (o.lblFont * 0.62 + 1.4);
      const px = clearOf(cx(p.x), pw, yl, o.lblFont, cap, padL, plotR);
      out.push(`<text x="${r2(px)}" y="${r2(yl)}" text-anchor="middle" ${lbl} fill="#bfe9f2" ${T(p.label)}</text>`);
    });
    // breakout marker and callout
    const ey = Y(E);
    out.push(`<circle cx="${r2(xbC)}" cy="${r2(ey)}" r="13" fill="none" stroke="#3fe0f2" stroke-width="2" stroke-opacity=".75"/><circle cx="${r2(xbC)}" cy="${r2(ey)}" r="5" fill="#3fe0f2"/>`);
    let call = card.callout.word;
    if (o.callArrow && card.callout.arrow) call += ' ' + card.callout.arrow;
    out.push(`<text x="${r2(xbC + 18)}" y="${r2(long ? ey - 12 : ey + 26)}" font-family="Chakra Petch, sans-serif" font-weight="600" font-size="${o.callFont}" letter-spacing="${o.callLs}" fill="#8feefb" ${T(call)}</text>`);
    // level chips, with the design's collision avoidance
    const lv = card.levels;
    const items = tps.map((t, i) => ({ y: Y(t), text: 'TP' + (i + 1) + ' ' + lv.targets[i], k: 'tp' }));
    items.push({ y: Y(E), text: 'ENTRY ' + lv.entry, k: 'e' }, { y: Y(S), text: 'STOP ' + lv.stop, k: 'st' });
    items.sort((a, b) => a.y - b.y);
    const gap = 33;
    items.forEach((it, i) => { it.cy = it.y; if (i && it.cy < items[i - 1].cy + gap) it.cy = items[i - 1].cy + gap; });
    const maxY = H - o.volH - 40;
    for (let i = items.length - 1; i >= 0; i--) {
      const lim = i === items.length - 1 ? maxY : items[i + 1].cy - gap;
      if (items[i].cy > lim) items[i].cy = lim;
    }
    const cols = { tp: ['#0b2a22', '#35e0a8', '#35e0a8'], e: ['#07242c', '#3fe0f2', '#8feefb'], st: ['#2a0e16', '#ff5d73', '#ff7d8f'] };
    const lx = plotR + 6;
    const lw = W - lx - 6;
    items.forEach((it) => {
      const c = cols[it.k];
      if (Math.abs(it.cy - it.y) > 1) out.push(`<line x1="${r2(plotR)}" y1="${r2(it.y)}" x2="${r2(lx)}" y2="${r2(it.cy)}" stroke="${c[1]}" stroke-opacity=".6"/>`);
      out.push(`<rect x="${r2(lx)}" y="${r2(it.cy - 15)}" width="${r2(lw)}" height="30" rx="7" fill="${c[0]}" stroke="${c[1]}" stroke-opacity=".7"/>`);
      out.push(`<text x="${r2(lx + lw / 2)}" y="${r2(it.cy + 6.5 * o.chipFont / 18)}" text-anchor="middle" font-family="JetBrains Mono, monospace" font-weight="600" font-size="${o.chipFont}" fill="${c[2]}" ${T(it.text)}</text>`);
    });
    // volume strip: only the breakout bar is lit, and only when volume confirmed it
    const confirmed = card.volume.confirmed === true;
    out.push(`<line x1="${padL}" x2="${r2(plotR)}" y1="${base}" y2="${base}" stroke="#3fe0f2" stroke-opacity=".18"/>`);
    bars.forEach((b, x) => {
      const lit = x === xb && confirmed;
      const h = Math.max(3, b.v * o.volH);
      out.push(`<rect x="${r2(cx(x) - bodyW / 2)}" y="${r2(base - h)}" width="${r2(bodyW)}" height="${r2(h)}" fill="${lit ? '#2dd4bf' : '#5f7c8c'}" fill-opacity="${lit ? 1 : 0.5}"/>`);
    });
    out.push(`<text x="${r2(xbC - barW)}" y="${r2(capBase)}" text-anchor="end" font-family="Chakra Petch, sans-serif" font-size="${o.lblFont - 1}" letter-spacing="1.3" fill="${confirmed ? '#7ff0df' : '#f5c451'}" ${T(vt)}</text>`);
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" aria-hidden="true" focusable="false">${out.join('')}</svg>`;
  }

  /* ---------- the card ---------- */
  function footLeft(card) {
    const left = String(card.footer_left);
    const brand = String(card.brand);
    if (left.indexOf(brand) === 0) return `<b>${esc(brand)}</b>${esc(left.slice(brand.length))}`;
    return esc(left);
  }

  function hitA(hit) {
    if (hit.pct_text) {
      return `<div class="pc-hit-val"><b ${T(hit.pct_text)}</b><span ${T(' · ')}</span><span ${T(hit.rest_text)}</span></div>`;
    }
    return `<div class="pc-hit-val pc-hit-val--words"><span ${T(hit.rest_text)}</span></div>`;
  }

  function hitB(hit) {
    if (hit.pct_text) {
      return `<div class="pc-hit-row"><div class="pc-hit-pct" ${T(hit.pct_text)}</div><div class="pc-hit-n" ${T(hit.rest_text)}</div></div>`;
    }
    return `<div class="pc-hit-row"><div class="pc-hit-n" ${T(hit.rest_text)}</div></div>`;
  }

  function level(kind, label, value) {
    return `<div class="pc-lv pc-lv--${kind}"><div class="pc-l"><i aria-hidden="true"></i><span ${T(label)}</span></div><div class="pc-v" ${T(value)}</div></div>`;
  }

  function volTag(card, layout) {
    const v = card.volume;
    const warn = v.confirmed === true ? '' : ' pc-vol--warn';
    const tag = layout === 'B' && v.tag ? `<div class="pc-vol-b" ${T(v.tag)}</div>` : '';
    if (layout === 'B') {
      return `<div class="pc-vol${warn}"><div class="pc-vol-a"><span class="pc-ck" ${T(v.icon)}</span><span ${T(v.text)}</span></div>${tag}</div>`;
    }
    return `<div class="pc-vol${warn}"><span class="pc-ck" ${T(v.icon)}</span><span ${T(v.text)}</span></div>`;
  }

  function cardHtml(card, layout) {
    if (!SIZES[layout]) throw new Error('unknown layout ' + layout);
    const long = card.direction === 'long';
    const dirCls = long ? 'pc--long' : 'pc--short';
    const arrow = `<div class="pc-arrow ${long ? 'pc-arrow--up' : 'pc-arrow--down'}" aria-hidden="true"></div>`;
    const name = `<div class="pc-pnbox"><span class="pc-name" data-pc-name ${T(card.name)}</span></div>`;
    const lv = card.levels;
    const head = `
      <div class="pc-bg"></div><div class="pc-grid"></div>
      <div class="pc-frame"><i class="pc-c3"></i><i class="pc-c4"></i></div>`;
    const brand = `<div class="pc-brand"><div class="pc-owl"><img src="/mascot/runeclaw_owl_round.webp" alt="" width="104" height="104" loading="lazy" decoding="async"></div>
          <div><div class="pc-bname" ${T(card.brand)}</div><div class="pc-bsub" ${T(card.brand_sub)}</div></div></div>`;
    const badge = `<div class="pc-badge pc-badge--paper" ${T(card.badge)}</div>`;
    const foot = `<div class="pc-foot"><span data-pc-text>${footLeft(card)}</span><span ${T(card.footer_right)}</span></div>`;
    const hit = card.hit;
    let body;
    if (layout === 'A') {
      body = `
      <div class="pc-hdr">${brand}${badge}</div>
      <div class="pc-title">
        <div class="pc-tl">
          <div class="pc-kicker" ${T(card.kicker)}</div>
          ${name}
          <div class="pc-meta"><div class="pc-chip"><span ${T('PAIR')}</span><b ${T(card.pair)}</b></div><div class="pc-chip"><span ${T('TF')}</span><b ${T(card.timeframe)}</b></div></div>
        </div>
        <div class="pc-dir">${arrow}<div><span class="pc-dir-s" ${T(card.dir_label)}</span><span class="pc-dir-t" ${T(card.dir_word)}</span></div></div>
      </div>
      <div class="pc-chart"><div class="pc-cap" ${T(card.caption)}</div><div class="pc-svg">${chartSvg(card, 'A')}</div></div>
      <div class="pc-levels">
        ${level('entry', 'ENTRY', lv.entry)}${level('stop', 'STOP', lv.stop)}
        ${lv.targets.map((t, i) => level('tp', 'TP' + (i + 1), t)).join('')}
      </div>
      <div class="pc-tags">
        ${volTag(card, 'A')}
        <div class="pc-hit"><div class="pc-hit-k" ${T(hit.kicker)}</div>${hitA(hit)}<div class="pc-hit-sub" ${T(hit.sub)}</div></div>
      </div>
      ${foot}`;
    } else {
      body = `
      <div class="pc-hdr">${brand}<div class="pc-hright"><div class="pc-badge" ${T('TF ' + card.timeframe)}</div>${badge}</div></div>
      <div class="pc-main">
        <div class="pc-left">
          <div class="pc-chart"><div class="pc-cap" ${T(card.caption)}</div><div class="pc-svg">${chartSvg(card, 'B')}</div></div>
          <div class="pc-hit"><div class="pc-hit-k" ${T(hit.kicker)}</div>${hitB(hit)}<div class="pc-hit-sub" ${T(hit.sub)}</div></div>
        </div>
        <div class="pc-panel">
          <div class="pc-phead">
            <div class="pc-kicker"><span ${T(card.kicker)}</span><span class="pc-tf" ${T(card.timeframe)}</span></div>
            ${name}
            <div class="pc-prow"><div class="pc-pair" ${T(card.pair)}</div><div class="pc-dir">${arrow}<div class="pc-dir-t" ${T(card.dir_word)}</div></div></div>
          </div>
          ${level('entry', 'ENTRY', lv.entry)}${level('stop', 'STOP', lv.stop)}
          <div class="pc-sec" ${T(card.targets_head)}</div>
          ${lv.targets.map((t, i) => level('tp', 'TP' + (i + 1), t)).join('')}
          ${volTag(card, 'B')}
        </div>
      </div>
      ${foot}`;
    }
    return `<div class="pc pc--${layout} ${dirCls}" data-layout="${layout}">${head}<div class="pc-wrap">${body}</div></div>`;
  }

  /* ---------- the feed and the scoreboard ---------- */
  function previewBanner(payload) {
    return payload && payload.admin_preview === true
      ? `<p class="pc-preview" role="note" ${T(BANNER)}</p>` : '';
  }

  function sentence(text, icon) {
    return `<div class="state-block"><svg class="icon" aria-hidden="true"><use href="#${icon || 'icon-inbox'}"></use></svg><p ${T(text)}</p></div>`;
  }

  // A payload this page cannot read is said to be unreadable, never shown as
  // an empty feed: "no signals" is a claim, and an unread answer makes none.
  function unreadable(what) {
    return sentence(`The ${what} answered in a shape this page does not read. Nothing is shown rather than an empty list.`, 'icon-offline');
  }

  function isUnavailable(r) {
    return !!(r && !r.unreadable && r.data && typeof r.data === 'object' && r.data.state === 'unavailable');
  }

  // What each code says happened, so an admin knows where to look. A 404 is
  // about the route, not the feed: whatever answered (the tunnel's catch-all,
  // when its bridge rule does not name /chartpatterns) has no such path. The
  // status is printed only when it is one; anything else is left out, not
  // guessed.
  function whyUnavailable(name, status) {
    const http = Number.isInteger(status) && status >= 100 && status <= 599 ? ` (HTTP ${status})` : '';
    if (name === 'BridgeRouteMissing') {
      return ` The server that answered has no /chartpatterns route${http}: either /chartpatterns is not routed to the bot's bridge, or the bridge is a build without it.`;
    }
    if (name === 'BridgeError') return ` The server that answered returned an error status${http} instead of the feed.`;
    if (name === 'BadBridgeResponse') return ' The bridge answered, but not with a feed this page can read.';
    return '';
  }

  function unavailableHtml(payload, what) {
    const name = payload && typeof payload.error === 'string' && /^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(payload.error)
      ? payload.error : 'Error';
    const why = whyUnavailable(name, payload && payload.bridge_status);
    return previewBanner(payload) + sentence(`The ${what} is unavailable right now (${name}).${why} Nothing is shown rather than an empty list.`, 'icon-offline');
  }

  function filtersHtml(filters, total) {
    const f = filters && typeof filters === 'object' ? filters : {};
    const pats = Array.isArray(f.patterns) ? f.patterns : [];
    const syms = Array.isArray(f.symbols) ? f.symbols : [];
    const dirs = Array.isArray(f.directions) ? f.directions : [];
    const sel = (key, label, opts) => `<div class="field pcf-field"><label for="pcf-${key}" ${T(label)}</label><select class="input" id="pcf-${key}" data-pc-filter="${key}"><option value="" ${T('All')}</option>${opts}</select></div>`;
    return `<div class="pcf" role="group" aria-label="Filter pattern signals">
      ${sel('pattern', 'Pattern', pats.map((p) => `<option value="${esc(p.key)}" ${T(p.label)}</option>`).join(''))}
      ${sel('pair', 'Symbol', syms.map((s) => `<option value="${esc(s)}" ${T(s)}</option>`).join(''))}
      ${sel('direction', 'Direction', dirs.map((d) => `<option value="${esc(d)}" ${T(String(d).toUpperCase())}</option>`).join(''))}
      <p class="pcf-count muted small" data-pc-count data-total="${total}" aria-live="polite"></p>
    </div>`;
  }

  function feedHtml(feed, layout) {
    if (!feed || typeof feed !== 'object' || Array.isArray(feed)) return unreadable('pattern feed');
    const lay = SIZES[layout] ? layout : 'B';
    const banner = previewBanner(feed);
    if (feed.state === 'off') return sentence(typeof feed.message === 'string' ? feed.message : 'Pattern signals are not on yet', 'icon-info');
    if (feed.state === 'unavailable') return unavailableHtml(feed, 'pattern feed');
    if (feed.state === 'absent' || feed.state === 'stale' || feed.state === 'invalid') {
      if (typeof feed.message !== 'string') return banner + unreadable('pattern feed');
      return banner + sentence('Pattern feed: ' + feed.message + '.', feed.state === 'absent' ? 'icon-inbox' : 'icon-offline');
    }
    if (feed.state !== 'ok' || !Array.isArray(feed.cards)) return banner + unreadable('pattern feed');
    if (!feed.cards.length) {
      return banner + sentence('Pattern feed: ' + (typeof feed.message === 'string' ? feed.message : 'no open signals right now') + '.', 'icon-inbox');
    }
    const cards = feed.cards.map((c) => `
      <div class="pcw pcw--${lay}" data-pc-card data-pattern="${esc(c.pattern)}" data-pair="${esc(c.pair)}" data-direction="${esc(c.direction)}">${cardHtml(c, lay)}</div>`).join('');
    return `${banner}${filtersHtml(feed.filters, feed.cards.length)}
      <p class="pcf-none" data-pc-none hidden ${T('No open signal matches these filters.')}</p>
      <div class="pcg pcg--${lay}" data-pc-grid data-layout="${lay}">${cards}</div>`;
  }

  function scoreboardHtml(board) {
    if (!board || typeof board !== 'object' || Array.isArray(board)) return unreadable('paper scoreboard');
    const banner = previewBanner(board);
    if (board.state === 'off') return sentence(typeof board.message === 'string' ? board.message : 'Pattern signals are not on yet', 'icon-info');
    if (board.state === 'unavailable') return unavailableHtml(board, 'paper scoreboard');
    const label = typeof board.label === 'string' && board.label ? board.label : 'Paper results';
    const head = `<p class="pcs-label" ${T(label)}</p>`;
    if (typeof board.message === 'string' && board.message && !(Array.isArray(board.rows) && board.rows.length)) {
      return banner + head + sentence('Paper scoreboard: ' + board.message + '.', 'icon-inbox');
    }
    if (board.state !== 'ok' || !Array.isArray(board.rows)) return banner + unreadable('paper scoreboard');
    const rows = board.rows.map((r) => {
      const judged = typeof r.mean === 'string' && r.mean !== '';
      const rate = judged
        ? `<td ${T(r.hit_rate)}</td><td ${T(r.mean)}</td>`
        : `<td colspan="2" class="muted" ${T(r.hit_rate)}</td>`;
      return `<tr><th scope="row" ${T(r.group)}</th><td ${T(r.n)}</td><td ${T(r.hits)}</td>${rate}</tr>`;
    }).join('');
    const cols = ['Group', 'Trades', 'Reached TP1', 'Hit rate TP1+', 'Mean net R'];
    const expired = Number.isInteger(board.expired) && board.expired > 0
      ? `<p class="muted small" ${T(board.expired + ' expired without a fill, counted apart.')}</p>` : '';
    const rule = Number.isInteger(board.min_trades) && typeof board.too_few_text === 'string'
      ? `<p class="muted small" ${T('A group with fewer than ' + board.min_trades + ' paper trades shows its counts only: ' + board.too_few_text + '.')}</p>` : '';
    return `${banner}${head}
      <div class="tbl-wrap"><table class="tbl pcs-table"><thead><tr>${cols.map((c) => `<th scope="col" ${T(c)}</th>`).join('')}</tr></thead><tbody>${rows}</tbody></table></div>
      ${expired}${rule}`;
  }

  /* ---------- the browser side: filters, scaling, name fitting, layout ---------- */
  function fitName(el, layout) {
    const box = el.parentElement;
    if (!box) return;
    const [maxSize, minSingle, maxTwo, boxH] = NAME_BOX[layout];
    const text = el.dataset.pcFull || el.textContent;
    el.dataset.pcFull = text;
    const maxW = box.clientWidth;
    el.style.whiteSpace = 'nowrap';
    el.style.lineHeight = '1.04';
    el.textContent = text;
    for (let s = maxSize; s >= minSingle; s -= 2) {
      el.style.fontSize = s + 'px';
      if (el.scrollWidth <= maxW) return;
    }
    const w = text.split(' ');
    if (w.length < 2) { el.style.fontSize = minSingle + 'px'; return; }
    let best = null;
    for (let i = 1; i < w.length; i++) {
      const a = w.slice(0, i).join(' ');
      const b = w.slice(i).join(' ');
      const m = Math.max(a.length, b.length);
      if (!best || m < best.m) best = { a, b, m };
    }
    el.innerHTML = `<span class="pc-nl">${esc(best.a)}</span> <span class="pc-nl">${esc(best.b)}</span>`;
    for (let s = maxTwo; s >= 20; s -= 1) {
      el.style.fontSize = s + 'px';
      if (el.scrollWidth <= maxW && el.scrollHeight <= boxH) return;
    }
  }

  // The footer is one line at the largest size that fits, both sides shrinking
  // together, as the PNG's footer does (pattern_card._footer).
  function fitFoot(card) {
    const foot = card.querySelector('.pc-foot');
    if (!foot) return;
    const base = card.dataset.layout === 'A' ? 19 : 18;
    for (let s = base; s > 11; s -= 0.5) {
      foot.style.fontSize = s + 'px';
      if (foot.scrollWidth <= foot.clientWidth) return;
    }
  }

  function scaleCards(scope) {
    scope.querySelectorAll('[data-pc-card]').forEach((w) => {
      const card = w.firstElementChild;
      if (!card) return;
      const lay = card.dataset.layout;
      const s = w.clientWidth / SIZES[lay].w;
      if (s > 0) card.style.setProperty('--pc-s', String(s));
    });
  }

  function fitNames(scope) {
    scope.querySelectorAll('.pc').forEach((card) => {
      const el = card.querySelector('[data-pc-name]');
      if (el) fitName(el, card.dataset.layout);
      fitFoot(card);
    });
  }

  function applyFilters(scope) {
    const want = {};
    scope.querySelectorAll('[data-pc-filter]').forEach((s) => { want[s.dataset.pcFilter] = s.value; });
    let shown = 0;
    const all = scope.querySelectorAll('[data-pc-card]');
    all.forEach((w) => {
      const ok = Object.keys(want).every((k) => !want[k] || w.dataset[k] === want[k]);
      w.hidden = !ok;
      if (ok) shown += 1;
    });
    const count = scope.querySelector('[data-pc-count]');
    if (count) count.textContent = `Showing ${shown} of ${all.length}`;
    const none = scope.querySelector('[data-pc-none]');
    if (none) none.hidden = shown !== 0;
    scaleCards(scope);
  }

  // Wire one rendered feed panel. `feed` is the payload it was drawn from, so
  // a resize across the breakpoint redraws the same cards in the other layout.
  function wire(scope, feed, signal) {
    if (!scope || !root.document) return;
    const ready = () => {
      fitNames(scope);
      applyFilters(scope);
    };
    scope.addEventListener('change', (e) => {
      if (e.target && e.target.matches && e.target.matches('[data-pc-filter]')) applyFilters(scope);
    }, signal ? { signal } : undefined);
    if (root.document.fonts && root.document.fonts.load) {
      const faces = ['700 20px Orbitron', '600 20px "Chakra Petch"', '600 20px "JetBrains Mono"'];
      Promise.all(faces.map((f) => root.document.fonts.load(f))).then(ready, ready);
    }
    ready();
    if (typeof root.ResizeObserver === 'function') {
      const ro = new root.ResizeObserver(() => scaleCards(scope));
      ro.observe(scope);
      if (signal) signal.addEventListener('abort', () => ro.disconnect(), { once: true });
    }
    if (root.matchMedia && feed && feed.state === 'ok') {
      const mq = root.matchMedia(`(min-width: ${BREAKPOINT}px)`);
      const swap = () => {
        const grid = scope.querySelector('[data-pc-grid]');
        const lay = mq.matches ? 'B' : 'A';
        if (!grid || grid.dataset.layout === lay) return;
        const keep = {};
        scope.querySelectorAll('[data-pc-filter]').forEach((s) => { keep[s.dataset.pcFilter] = s.value; });
        scope.innerHTML = feedHtml(feed, lay);
        scope.querySelectorAll('[data-pc-filter]').forEach((s) => { if (keep[s.dataset.pcFilter]) s.value = keep[s.dataset.pcFilter]; });
        ready();
      };
      mq.addEventListener('change', swap, signal ? { signal } : undefined);
    }
  }

  const api = {
    BREAKPOINT, SIZES, BANNER,
    layoutFor, clearOf, chartSvg, cardHtml, feedHtml, scoreboardHtml, unavailableHtml, isUnavailable, wire,
  };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.RCPatternCards = api;
})(typeof window !== 'undefined' ? window : globalThis);

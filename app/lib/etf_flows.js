'use strict';
/**
 * US spot crypto ETF flows: a READ-ONLY reading of public market facts.
 *
 * The daily net creations and redemptions of the US spot Bitcoin, Ether and
 * Solana ETFs, from SoSoValue's open API (v1, `openapi.sosovalue.com`). Every
 * request needs a key, `SOSOVALUE_API_KEY`, sent as `x-soso-api-key`; with
 * none set the source is not asked. ONE reading, rendered by both surfaces:
 * the Markets panel reads `GET /api/market/etf-flows`, and Telegram's `/etf`
 * fetches the card route, which hands the bot this payload to draw as a
 * picture. There is no Python copy of any figure here.
 *
 * Until December 2026 this asked SoSoValue's keyless v2 endpoints. Their
 * current spec has none, and a request without a key is answered 401, so
 * the panel failed on every view and the log said nothing.
 *
 * When the source gives no reading (the key refused, a timeout, an outage),
 * the last good reading is served marked `stale: {since}`, with its own
 * `fetched_at`, and the cause is logged as counts from a closed set. With no
 * good reading in this process yet, the read still THROWS. The last good
 * reading lives in memory, so a restart starts without one.
 *
 * The per-fund breakdown and the coin estimate read a metrics part (each
 * fund's flow, the funds' coin holdings) that the v1 API does not serve in
 * one call; the reading passes none, so they are absent, never zero.
 *
 * What is measured and what is derived, stated because a derived figure
 * printed beside a measured one reads as one:
 *   - MEASURED, as the source states them: each trading day's net flow in
 *     dollars per asset, each fund's net flow on the latest reported day, and
 *     each asset's net assets and coin holdings on that day.
 *   - DERIVED here: the week's net flow (a sum of the days that were read,
 *     with the count beside it), the coin amount of that flow (the dollar
 *     flow divided by the funds' own net-asset-implied price on the latest
 *     day, so it is an estimate, marked `approx`), and, for Bitcoin only, how
 *     many days of new issuance that amount equals (450 BTC a day is a
 *     protocol constant, not a reading).
 *
 * Nothing is read as zero. A day the source listed with no readable flow is
 * counted as unread and left out of the sum; a fund whose flow is dated
 * another day is unread for this day; an asset the source did not answer for
 * is named as unread. A reading with no asset read at all THROWS, so the
 * panel paints its failure state rather than "no flows".
 *
 * Market data only: nothing here trades or sizes anything.
 */

const { esc } = require('./esc');

/** SoSoValue's open API, v1: one server, and a key on every request. */
const API = 'https://openapi.sosovalue.com/openapi/v1';
const SOURCE = Object.freeze({
  name: 'SoSoValue',
  url: 'https://sosovalue.com/assets/etf/us-btc-spot',
});

/** The window the weekly figure covers: calendar days ending on the latest
 *  reported trading day, inclusive. Weekends list no row, so a week is
 *  usually five trading days and the payload says how many were read. */
const WINDOW_DAYS = 7;

/** Bitcoin issuance per day: 3.125 BTC a block since the April 2024 halving,
 *  about 144 blocks a day. A constant, used only for the derived takeaway. */
const BTC_ISSUANCE_PER_DAY = 450;

const ASSETS = Object.freeze([
  { key: 'btc', symbol: 'BTC', name: 'Bitcoin' },
  { key: 'eth', symbol: 'ETH', name: 'Ether' },
  { key: 'sol', symbol: 'SOL', name: 'Solana' },
]);

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

/** A finite number, or null. `''`, a bool and junk are not zero. */
function num(v) {
  if (v == null || typeof v === 'boolean') return null;
  if (typeof v === 'string' && !v.trim()) return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** A `YYYY-MM-DD` date the calendar accepts, or null. */
function dateOf(s) {
  if (typeof s !== 'string' || !DATE_RE.test(s)) return null;
  const t = Date.parse(`${s}T00:00:00Z`);
  return Number.isFinite(t) && new Date(t).toISOString().slice(0, 10) === s ? s : null;
}

function dayIndex(d) { return Date.parse(`${d}T00:00:00Z`) / 86400000; }

/**
 * One metrics field: `{value, lastUpdateDate, status}`. A status other than
 * the source's `'1'` is a value it did not stand behind, so it is unread.
 */
function field(f) {
  if (!f || typeof f !== 'object') return { value: null, date: null };
  const date = dateOf(f.lastUpdateDate);
  if (f.status != null && String(f.status) !== '1') return { value: null, date };
  return { value: num(f.value), date };
}

/** A sum over the rows that were read, with the count beside it. */
function sumRead(days) {
  const read = days.filter((d) => d.net_flow_usd != null);
  return {
    net_flow_usd: read.length ? read.reduce((a, d) => a + d.net_flow_usd, 0) : null,
    days_read: read.length,
    days_listed: days.length,
  };
}

/**
 * One asset's reading from its daily history and its latest-day metrics.
 * Either input may be null (the source did not answer for it); the history
 * decides whether the asset is read at all, and the metrics only add the
 * funds and the coin estimate.
 */
function assetReading(asset, hist, metrics) {
  const base = { key: asset.key, symbol: asset.symbol, name: asset.name };
  if (!Array.isArray(hist)) return { ...base, read: false, reason: 'unavailable' };
  const byDate = new Map();
  for (const r of hist) {
    if (!r || typeof r !== 'object') continue;
    const d = dateOf(r.date);
    if (!d || byDate.has(d)) continue;
    byDate.set(d, num(r.total_net_inflow));
  }
  if (!byDate.size) return { ...base, read: false, reason: 'no_rows' };
  const dates = [...byDate.keys()].sort();
  const latest = dates[dates.length - 1];
  const last = dayIndex(latest);
  const span = (lo, hi) => dates
    .filter((d) => { const n = dayIndex(d); return n > last - hi && n <= last - lo; })
    .map((d) => ({ date: d, net_flow_usd: byDate.get(d) }));
  const days = span(0, WINDOW_DAYS);
  const week = sumRead(days);

  const m = metrics && typeof metrics === 'object' ? metrics : null;
  const assets = m ? field(m.totalNetAssets) : { value: null, date: null };
  const holdings = m ? field(m.totalTokenHoldings) : { value: null, date: null };
  // The funds' own price for one coin on the latest day: net assets over
  // coins held, both stated for the SAME day. A different day, a zero or an
  // unread field leaves no price, and so no coin estimate.
  const price = assets.value > 0 && holdings.value > 0 && assets.date && assets.date === holdings.date
    ? assets.value / holdings.value : null;
  const coins = price != null && week.net_flow_usd != null ? week.net_flow_usd / price : null;

  const fundsDate = m ? field(m.dailyNetInflow).date : null;
  const funds = m && Array.isArray(m.list) ? m.list.filter((f) => f && typeof f === 'object').map((f) => {
    const flow = field(f.dailyNetInflow);
    const onDay = flow.value != null && fundsDate != null && flow.date === fundsDate;
    return {
      ticker: String(f.ticker || '').trim().slice(0, 12) || null,
      provider: String(f.institute || '').trim().slice(0, 40) || null,
      net_flow_usd: onDay ? flow.value : null,
    };
  }) : null;

  return {
    ...base,
    read: true,
    latest_date: latest,
    days,
    week: { ...week, coins, approx: coins != null },
    latest_day_flow_usd: byDate.get(latest),
    implied_price: price,
    implied_price_date: price != null ? assets.date : null,
    funds_date: funds ? fundsDate : null,
    funds,
    providers: funds ? providerRows(funds) : null,
  };
}

/**
 * The funds grouped by provider (Grayscale runs two). A provider's figure is
 * the sum of its funds that were read; `funds_read` beside `funds` says when
 * that sum is partial. Ranked by the size of the flow either way.
 */
function providerRows(funds) {
  const groups = new Map();
  for (const f of funds) {
    const name = f.provider || f.ticker || 'unnamed fund';
    const g = groups.get(name) || { provider: name, tickers: [], net_flow_usd: null, funds: 0, funds_read: 0 };
    g.funds += 1;
    if (f.ticker) g.tickers.push(f.ticker);
    if (f.net_flow_usd != null) {
      g.funds_read += 1;
      // The first fund read starts the sum; a provider none of whose funds
      // were read keeps null, never a measured zero.
      g.net_flow_usd = g.net_flow_usd == null ? f.net_flow_usd : g.net_flow_usd + f.net_flow_usd;
    }
    groups.set(name, g);
  }
  return [...groups.values()].sort((a, b) => {
    if (a.net_flow_usd == null) return b.net_flow_usd == null ? 0 : 1;
    if (b.net_flow_usd == null) return -1;
    return Math.abs(b.net_flow_usd) - Math.abs(a.net_flow_usd);
  });
}

/**
 * The whole reading. `raw` is `{btc: {hist, metrics}, ...}` with null for a
 * part the source did not answer. The headline total sums the assets whose
 * week ends on the same latest day; an asset reported on an earlier day is
 * named rather than folded into a total for a different week.
 */
function buildEtfFlows(raw, nowMs) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const assets = ASSETS.map((a) => {
    const part = src[a.key] && typeof src[a.key] === 'object' ? src[a.key] : {};
    return assetReading(a, part.hist ?? null, part.metrics ?? null);
  });
  const read = assets.filter((a) => a.read);
  const asOf = read.length ? read.map((a) => a.latest_date).sort().slice(-1)[0] : null;
  const inTotal = read.filter((a) => a.latest_date === asOf && a.week.net_flow_usd != null);
  const total = inTotal.length ? inTotal.reduce((s, a) => s + a.week.net_flow_usd, 0) : null;
  const btc = read.find((a) => a.key === 'btc');
  let takeaway = null;
  if (btc && btc.week.coins != null && btc.week.coins !== 0) {
    takeaway = {
      symbol: 'BTC',
      coins: btc.week.coins,
      issuance_per_day: BTC_ISSUANCE_PER_DAY,
      days_of_issuance: Math.abs(btc.week.coins) / BTC_ISSUANCE_PER_DAY,
      direction: btc.week.coins > 0 ? 'inflow' : 'outflow',
    };
  }
  return {
    source: SOURCE,
    window_days: WINDOW_DAYS,
    as_of: asOf,
    window_start: asOf ? new Date((dayIndex(asOf) - (WINDOW_DAYS - 1)) * 86400000).toISOString().slice(0, 10) : null,
    assets,
    total: {
      net_flow_usd: total,
      assets_in_total: inTotal.map((a) => a.symbol),
      assets_read: read.length,
      assets_tracked: ASSETS.length,
    },
    takeaway,
    fetched_at: Number.isFinite(nowMs) ? new Date(nowMs).toISOString() : null,
  };
}

// ── Fetch (injectable) ───────────────────────────────────────────────────────

/** Trading days asked per asset. The week needs at most five; ten still
 *  covers it across a holiday or a late print. The source serves only its
 *  latest month. */
const HISTORY_LIMIT = 10;

/** Why a read of the source failed: a closed set. The log counts these, and
 *  nothing the source wrote reaches it. */
const FAILURE_KINDS = Object.freeze([
  'no_key',          // SOSOVALUE_API_KEY is not set, so nothing was asked
  'unauthorized',    // 401: the key was not accepted
  'forbidden',       // 403: refused, a blocked address or a plan that does not cover it
  'rate_limited',    // 429
  'source_error',    // 5xx
  'http_error',      // any other answer that is not a success
  'timeout',         // no answer within the deadline
  'network',         // no connection
  'unreadable',      // an answer that is not the JSON envelope
  'source_refusal',  // the envelope's own code is not 0
  'empty',           // a success with no data
  'error',           // anything else, our own code included
]);

/** A failed read, carrying its cause. A cause outside the set is `error`. */
function sourceError(kind) {
  const e = new Error(`ETF source: ${kind}`);
  e.kind = FAILURE_KINDS.includes(kind) ? kind : 'error';
  return e;
}

/** One GET of the v1 API: the envelope's `data`, or a `sourceError`. */
async function sosoGetHttp(p, query) {
  const key = String(process.env.SOSOVALUE_API_KEY || '').trim();
  if (!key) throw sourceError('no_key');
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 10000);
  try {
    let r;
    try {
      r = await fetch(`${API}/${p}?${new URLSearchParams(query)}`, {
        method: 'GET',
        signal: ctl.signal,
        headers: { accept: 'application/json', 'x-soso-api-key': key },
      });
    } catch (e) {
      throw sourceError(e && e.name === 'AbortError' ? 'timeout' : 'network');
    }
    if (r.status === 401) throw sourceError('unauthorized');
    if (r.status === 403) throw sourceError('forbidden');
    if (r.status === 429) throw sourceError('rate_limited');
    if (r.status >= 500) throw sourceError('source_error');
    if (!r.ok) throw sourceError('http_error');
    let d;
    try {
      d = await r.json();
    } catch (e) {
      throw sourceError(e && e.name === 'AbortError' ? 'timeout' : 'unreadable');
    }
    if (!d || typeof d !== 'object') throw sourceError('unreadable');
    // `code: 0` is the source's success; anything else is a refusal whatever
    // `data` holds.
    if (d.code !== 0) throw sourceError('source_refusal');
    if (d.data == null) throw sourceError('empty');
    return d.data;
  } finally {
    clearTimeout(timer);
  }
}

let sosoGet = sosoGetHttp;
let now = () => Date.now();

/** Swap the fetcher (tests). Forgets the cached reading and any outage. */
function setSosoFetcher(fn) { sosoGet = fn || sosoGetHttp; _good = null; _outage = null; }
/** Swap the clock (tests). */
function setClock(fn) { now = fn || (() => Date.now()); }

const CACHE_MS = 10 * 60_000;
/** After a read that reached nothing, the source is not asked again for
 *  this long, so a refusing source is not asked on every view. */
const FAIL_BACKOFF_MS = 2 * 60_000;

let _good = null;     // { at, flows }: the last reading that read an asset
let _outage = null;   // { since, at, sig }: reads that reached nothing, since `since`

/** The last good reading, marked stale since the outage began; or a throw. */
function lastGoodOrThrow() {
  if (!_good) throw new Error('ETF flows unavailable');
  return { ..._good.flows, stale: { since: new Date(_outage.since).toISOString() } };
}

/**
 * The reading, cached ten minutes (the source is daily). A read that reached
 * no asset serves the last good reading marked stale, or THROWS when there
 * is none: that is a failed read, never "no flows". A read that reached some
 * assets is the current reading and names the rest.
 */
async function getEtfFlows() {
  const t = now();
  if (_good && !_outage && t - _good.at < CACHE_MS) return _good.flows;
  if (_outage && t - _outage.at < FAIL_BACKOFF_MS) return lastGoodOrThrow();
  const raw = {};
  const causes = {};
  // Sequential on purpose: three small calls to one API, no burst.
  for (const a of ASSETS) {
    let hist = null;
    try {
      hist = await sosoGet('etfs/summary-history', { symbol: a.symbol, country_code: 'US', limit: HISTORY_LIMIT });
      if (hist == null) causes[a.key] = 'empty';
    } catch (e) {
      causes[a.key] = e && FAILURE_KINDS.includes(e.kind) ? e.kind : 'error';
    }
    raw[a.key] = { hist, metrics: null };
  }
  const flows = buildEtfFlows(raw, now());
  if (flows.total.assets_read) {
    if (_outage) console.warn('etf_flows: the source answers again');
    _outage = null;
    _good = { at: now(), flows };
    return flows;
  }
  // One line per change of cause, never per view: the causes as counts.
  const counts = {};
  for (const a of flows.assets) {
    const k = causes[a.key] || a.reason || 'error';
    counts[k] = (counts[k] || 0) + 1;
  }
  const sig = Object.keys(counts).sort().map((k) => `${k} ×${counts[k]}`).join(', ');
  if (!_outage) _outage = { since: t, at: t, sig: null };
  _outage.at = t;
  if (_outage.sig !== sig) {
    _outage.sig = sig;
    console.warn(`etf_flows: the source gave no reading (${sig}); `
      + (_good ? `serving the last good reading, read ${_good.flows.fetched_at}` : 'no earlier reading to serve'));
  }
  return lastGoodOrThrow();
}

// ── Rendering (shared by the chat card) ──────────────────────────────────────

/** A signed dollar figure: `+$310.2M`, `-$1.3B`, or an em dash. */
function usdSigned(v) {
  const n = num(v);
  if (n == null) return '—';
  const a = Math.abs(n);
  const sign = n > 0 ? '+' : n < 0 ? '-' : '';
  if (a >= 1e9) return `${sign}$${(a / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `${sign}$${(a / 1e6).toFixed(1)}M`;
  if (a >= 1e3) return `${sign}$${(a / 1e3).toFixed(1)}K`;
  return `${sign}$${a.toFixed(0)}`;
}

/** A signed coin amount, marked as the estimate it is: `≈ +3,710 BTC`. */
function coinsSigned(v, symbol) {
  const n = num(v);
  if (n == null) return null;
  const a = Math.abs(n);
  const digits = a >= 100 ? 0 : a >= 1 ? 1 : 3;
  return `≈ ${n > 0 ? '+' : n < 0 ? '-' : ''}${a.toLocaleString('en-US', { maximumFractionDigits: digits })} ${symbol}`;
}

function shortDate(d) {
  if (!dateOf(d)) return '—';
  return new Date(`${d}T00:00:00Z`).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
}

/** The window as words: `Sep 22 – Sep 28`. */
function windowWords(flows) {
  return flows.as_of ? `${shortDate(flows.window_start)} – ${shortDate(flows.as_of)}` : '—';
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** An ISO time as `7 Dec 10:06 UTC`, or an em dash. The panel carries a
 *  copy (`etfWhen`); a test holds the two equal. */
function whenUtc(iso) {
  if (typeof iso !== 'string' || !iso.trim()) return '—';
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return '—';
  const d = new Date(t);
  const two = (n) => String(n).padStart(2, '0');
  return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${two(d.getUTCHours())}:${two(d.getUTCMinutes())} UTC`;
}

/** The stale note for a reading served while the source does not answer,
 *  or null for a fresh one. */
function staleNote(flows) {
  const st = flows && flows.stale;
  if (!st || typeof st !== 'object') return null;
  return `stale: the source has not answered since ${whenUtc(st.since)}; `
    + `these figures were read ${whenUtc(flows.fetched_at)}`;
}

/** Why an asset was not read, in words. */
const UNREAD_WORDS = Object.freeze({
  unavailable: 'the source did not answer',
  no_rows: 'the source listed no days',
});

/** The provider line for one asset's latest day, or null with no funds. */
function providerLine(a) {
  if (!a.providers || !a.providers.length) return null;
  const moved = a.providers.filter((p) => p.net_flow_usd != null && p.net_flow_usd !== 0);
  const flat = a.providers.filter((p) => p.net_flow_usd === 0 && p.funds_read === p.funds).length;
  const unread = a.providers.filter((p) => p.funds_read < p.funds).length;
  const top = moved.slice(0, 4).map((p) => `${esc(p.provider)} ${usdSigned(p.net_flow_usd)}`);
  const parts = [top.length ? top.join(' · ') : 'no provider reported a flow'];
  if (flat) parts.push(`${flat} of ${a.providers.length} providers reported no flow`);
  if (unread) parts.push(`${unread} not read for this day`);
  return `${esc(a.symbol)} funds on ${shortDate(a.funds_date)}: ${parts.join(' · ')}`;
}

/** The takeaway sentence, labelled as derived, or null. */
function takeawayLine(flows) {
  const t = flows.takeaway;
  if (!t) return null;
  const days = t.days_of_issuance >= 10 ? t.days_of_issuance.toFixed(0) : t.days_of_issuance.toFixed(1);
  const verb = t.direction === 'inflow' ? 'Net buying' : 'Net selling';
  return `${verb} of ${coinsSigned(t.coins, t.symbol).replace(/^≈ [+-]/, '≈ ')} is about ${days} days of `
    + `newly mined bitcoin (derived: ${t.issuance_per_day} BTC a day since the 2024 halving).`;
}

/**
 * The ETF flows card — the reading both surfaces render. It carries the
 * payload as `data` too, so the Telegram command can draw the picture from
 * the same figures rather than a second reading of the source.
 */
async function etfChatCard() {
  const flows = await getEtfFlows();
  const lines = [];
  // The stale note is on the first line: the Telegram picture's caption
  // keeps it.
  const stale = staleNote(flows);
  lines.push(`📊 <b>US spot crypto ETF flows</b> — ${windowWords(flows)}`
    + (stale ? ` · <i>${esc(stale)}</i>` : ''));
  const inTotal = flows.total.assets_in_total;
  lines.push(`Net: <b>${usdSigned(flows.total.net_flow_usd)}</b>`
    + (inTotal.length ? ` across ${inTotal.join(', ')}` : ''));
  lines.push('');
  for (const a of flows.assets) {
    if (!a.read) {
      lines.push(`• ${esc(a.symbol)}: not read (${UNREAD_WORDS[a.reason] || 'unreadable'})`);
      continue;
    }
    const coins = coinsSigned(a.week.coins, a.symbol);
    const partial = a.week.days_read < a.week.days_listed
      ? ` (${a.week.days_read} of ${a.week.days_listed} days read)` : '';
    const stale = a.latest_date !== flows.as_of ? ` — last reported ${shortDate(a.latest_date)}, not in the total` : '';
    lines.push(`• ${esc(a.symbol)} <b>${usdSigned(a.week.net_flow_usd)}</b>`
      + (coins ? ` (${coins})` : '') + `${partial} · last day ${usdSigned(a.latest_day_flow_usd)}${stale}`);
  }
  const btc = flows.assets.find((a) => a.key === 'btc' && a.read);
  const prov = btc ? providerLine(btc) : null;
  if (prov) { lines.push(''); lines.push(prov); }
  const take = takeawayLine(flows);
  if (take) { lines.push(''); lines.push(take); }
  lines.push('');
  lines.push(`<i>Source: ${esc(flows.source.name)}, daily US spot ETF net creations and redemptions. `
    + 'Coin amounts are estimates at the funds\' net-asset-implied price on the latest day. '
    + 'Market data only — nothing here trades.</i>');
  return { reply_html: lines.join('<br>'), intent: 'etf_flows', data: flows };
}

module.exports = {
  ASSETS, SOURCE, WINDOW_DAYS, BTC_ISSUANCE_PER_DAY,
  num, dateOf, field, assetReading, providerRows, buildEtfFlows,
  FAILURE_KINDS, FAIL_BACKOFF_MS, sourceError, sosoGetHttp,
  getEtfFlows, setSosoFetcher, setClock, etfChatCard,
  usdSigned, coinsSigned, windowWords, whenUtc, staleNote, providerLine, takeawayLine,
};

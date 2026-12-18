/**
 * Strategy Lab proxy — forwards to the bot bridge's /lab/* endpoints so
 * logged-in users can run bounded backtests on the frozen benchmark
 * snapshots from the dashboard. The bridge enforces the hard limits (one
 * job at a time, whitelisted datasets/symbols, clamped params, subprocess
 * timeout); this layer adds login + a per-IP rate limit so anonymous
 * traffic can't occupy the single job slot.
 */

const express = require('express');
const http = require('http');
const https = require('https');
const { authMiddleware } = require('../auth');
const { rateLimit, ipKey } = require('../lib/rate_limit');

const router = express.Router();

const BOT_API_URL = (process.env.BOT_API_URL || 'http://localhost:8000').replace(/\/+$/, '');

// Markets forwarded per request: a bound against garbage, not a run's cap.
// The bridge's own `_MAX_SYMBOLS` and `_MAX_SCANNER_SYMBOLS` are the caps.
const MAX_FORWARDED_SYMBOLS = 64;

router.use(authMiddleware);

// Light per-IP limiter: the Lab is polled every few seconds while a job
// runs, so allow bursts but stop hammering. Shared by every web instance.
router.use(rateLimit({ name: 'lab', windowMs: 60000, max: 60, key: ipKey, message: 'Too many requests' }));

// What this route says when the bridge fails. A failure names a class, as
// routes/chart_patterns.js does for the same bridge, and `detail` is one of
// these sentences: never the bridge's own text, an errno or an address.
const CLASS_NAME = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
const FAILURE_DETAIL = Object.freeze({
  BridgeOffline: 'The Strategy Lab could not reach the bot analysis bridge (api_bridge.py on the bot host).',
  BridgeTimeout: 'The bot analysis bridge did not answer in time.',
  BadBridgeResponse: 'The bot analysis bridge answered in a shape the Strategy Lab does not read.',
  BridgeRouteMissing: 'Nothing answered at the path the Strategy Lab asked the bot analysis bridge for: the bridge, or the tunnel in front of it, has no route for it.',
  BridgeError: 'The bot analysis bridge reported a failure.',
});
const RELAY_TIMEOUT_MS = 15000;
// The bridge's refusals of a caller's own request are one sentence each
// (bot/api/lab.py, HTTPException detail). Longer, or not one line, is not one.
const REFUSAL_MAX = 300;

// What the bridge's framework answers for a path it has no route for. It is
// not a refusal of anything the caller asked.
const NO_ROUTE_DETAIL = 'Not Found';

function failure(status, name, bridgeStatus) {
  const data = { error: name, detail: FAILURE_DETAIL[name] || FAILURE_DETAIL.BridgeError };
  if (bridgeStatus !== undefined) data.bridge_status = bridgeStatus;
  return { status, data };
}

/**
 * What the caller is sent for the bridge's answer `status` and parsed `body`
 * (undefined when the body was not JSON). The status decides before the body
 * does, as in routes/chart_patterns.js: a reply that is not 2xx is never
 * BadBridgeResponse.
 *
 *   2xx, a JSON object     the object, whole
 *   2xx, anything else     502 BadBridgeResponse
 *   4xx, an object with    the status and that sentence: the bridge's refusal
 *     a one-sentence       of this caller's request ("Unknown dataset",
 *     `detail`             "Unknown job.", "A backtest is already running"),
 *                          which the Lab's message line shows
 *   404, anything else     502 BridgeRouteMissing, bridge_status 404: the
 *                          tunnel's empty catch-all, or the framework's own
 *                          "Not Found". The route is missing, not the job.
 *   4xx, another object    the status and BridgeRefused, nothing from the body
 *   any other reply        the class the bridge named in `error`, or
 *                          BridgeError with bridge_status. The status is the
 *                          bridge's 5xx where it sent one, else 502.
 */
function answerFor(status, body) {
  const isObject = !!body && typeof body === 'object' && !Array.isArray(body);
  if (status >= 200 && status <= 299) {
    return isObject ? { status, data: body } : failure(502, 'BadBridgeResponse');
  }
  if (isObject && status >= 400 && status <= 499) {
    const d = body.detail;
    const sentence = typeof d === 'string' && d.length > 0 && d.length <= REFUSAL_MAX && !/[\r\n]/.test(d);
    const noRoute = status === 404 && (!sentence || d === NO_ROUTE_DETAIL);
    if (!noRoute) return { status, data: sentence ? { detail: d } : { error: 'BridgeRefused' } };
  }
  if (status === 404) return failure(502, 'BridgeRouteMissing', 404);
  const page = status >= 500 && status <= 599 ? status : 502;
  // BadBridgeResponse belongs to a 2xx reply alone, whoever spells it.
  const named = isObject && typeof body.error === 'string' && CLASS_NAME.test(body.error)
    && body.error !== 'BadBridgeResponse';
  return named ? failure(page, body.error) : failure(page, 'BridgeError', status);
}

// `base` is a plain first parameter, and the default relay is built by
// makeRelay(BOT_API_URL): the shape
// test/the_tunnel_routes_every_bridge_path_the_site_asks.test.js reads to
// find the bridge paths this module asks for.
function makeRelay(base, timeoutMs = RELAY_TIMEOUT_MS) {
  return function (method, path, body) {
    return new Promise((resolve) => {
      const url = `${base}${path}`;
      const mod = url.startsWith('https:') ? https : http;
      const payload = body ? JSON.stringify(body) : null;
      const req = mod.request(url, {
        method,
        timeout: timeoutMs,
        headers: payload ? { 'Content-Type': 'application/json' } : {},
      }, (res) => {
        let d = '';
        res.on('data', c => d += c);
        res.on('end', () => {
          let parsed;
          try { parsed = JSON.parse(d); } catch (e) { parsed = undefined; }
          resolve(answerFor(res.statusCode, parsed));
        });
        // A bridge that goes away mid-answer never ends the response, and
        // the caller would wait for good. A cut-off answer is not one.
        res.on('close', () => { if (!res.complete) resolve(failure(502, 'BadBridgeResponse')); });
      });
      // The first to resolve wins: destroying a timed-out request also emits
      // 'error', which then resolves nothing.
      req.on('timeout', () => { resolve(failure(504, 'BridgeTimeout')); req.destroy(); });
      req.on('error', () => resolve(failure(503, 'BridgeOffline')));
      if (payload) req.write(payload);
      req.end();
    });
  };
}

const defaultRelay = makeRelay(BOT_API_URL);
let activeRelay = defaultRelay;

function relay(method, path, body) {
  return activeRelay(method, path, body);
}

function setRelayForTests(fn) {
  activeRelay = fn || defaultRelay;
}

router.get('/meta', async (req, res) => {
  const r = await relay('GET', '/lab/meta');
  res.status(r.status).json(r.data);
});

router.post('/run', async (req, res) => {
  const b = req.body || {};
  // Shape-check here so garbage never reaches the bridge; the bridge
  // re-validates against the actual snapshot manifests.
  const body = {
    dataset: String(b.dataset || ''),
    // The bridge caps a run's markets itself (`bot/api/lab.py`: four, or the
    // scanner's whole universe). Four here cut the Limit Entry Scanner card
    // to four of its markets; this bound only keeps garbage out.
    symbols: Array.isArray(b.symbols) ? b.symbols.slice(0, MAX_FORWARDED_SYMBOLS).map(String) : [],
    last_bars: parseInt(b.last_bars, 10) || 1500,
    confidence_threshold: parseFloat(b.confidence_threshold) || 0,
    balance: parseFloat(b.balance) || 10000,
  };
  // Optional preset entry gates (marketplace "Reproduce in Lab"). Forwarded only
  // when present; the bridge validates/clamps them. Omitted -> a normal run.
  if (b.volume_spike_min != null && b.volume_spike_min !== '') {
    body.volume_spike_min = parseFloat(b.volume_spike_min);
  }
  if (b.regime_filter) body.regime_filter = String(b.regime_filter).slice(0, 20);
  if (b.rsi_max != null && b.rsi_max !== '') body.rsi_max = parseFloat(b.rsi_max);
  if (b.rsi_min != null && b.rsi_min !== '') body.rsi_min = parseFloat(b.rsi_min);
  if (b.direction) body.direction = String(b.direction).slice(0, 16);
  if (b.ma_fast != null && b.ma_fast !== '') body.ma_fast = parseInt(b.ma_fast, 10);
  if (b.ma_slow != null && b.ma_slow !== '') body.ma_slow = parseInt(b.ma_slow, 10);
  if (b.ma_timeframe) body.ma_timeframe = String(b.ma_timeframe).slice(0, 8);
  if (b.ma_symbols) body.ma_symbols = String(b.ma_symbols).slice(0, 64);
  if (b.ma_target_weight != null && b.ma_target_weight !== '') {
    body.ma_target_weight = parseFloat(b.ma_target_weight);
  }
  if (b.ma_max_gross_leverage != null && b.ma_max_gross_leverage !== '') {
    body.ma_max_gross_leverage = parseFloat(b.ma_max_gross_leverage);
  }
  if (b.ma_utilization != null && b.ma_utilization !== '') {
    body.ma_utilization = parseFloat(b.ma_utilization);
  }
  if (b.leverage != null && b.leverage !== '') body.leverage = parseInt(b.leverage, 10);
  if (b.signal_confidence != null && b.signal_confidence !== '') {
    body.signal_confidence = parseFloat(b.signal_confidence);
  }
  // The ATR exits a card was measured with (Scalper's stop and target).
  if (b.sl_atr_mult != null && b.sl_atr_mult !== '') body.sl_atr_mult = parseFloat(b.sl_atr_mult);
  if (b.tp_atr_mult != null && b.tp_atr_mult !== '') body.tp_atr_mult = parseFloat(b.tp_atr_mult);
  // The breaker reset the card's run modelled. The bot refuses anything that
  // is not a count, so a value that does not parse is forwarded as written
  // and refused there: `Number('x')` is NaN, which JSON writes as null, and
  // null is "no reset", a run at 0 under the card's name.
  if (b.breaker_reset_bars != null && b.breaker_reset_bars !== '') {
    const n = Number(b.breaker_reset_bars);
    body.breaker_reset_bars = Number.isFinite(n) ? n : String(b.breaker_reset_bars).slice(0, 16);
  }
  // The Limit Entry Scanner's own run: its name, its numbers and its 4h trend
  // filter, as the card carries them. Each is forwarded as written and
  // checked by the bot, which refuses a config that is not an object and a
  // filter that is not a boolean. Dropped here, the first ran the house
  // pipeline under the scanner card's name, the second the scanner on its
  // default numbers, and the third a run without the filter.
  if (b.scanner) body.scanner = String(b.scanner).slice(0, 32);
  if (b.scanner_config != null) body.scanner_config = b.scanner_config;
  if (b.trend_4h != null && b.trend_4h !== '') {
    body.trend_4h = typeof b.trend_4h === 'boolean' ? b.trend_4h : String(b.trend_4h).slice(0, 8);
  }
  // The run's debrief opt-out (`"debrief": false`, bot LLM_SUMMARY_HOOKS).
  // Forwarded as written: dropped here, a run that asked to be left out of
  // the debrief would be sent to the model anyway. The bot refuses a value
  // that is not a boolean.
  if (b.debrief != null && b.debrief !== '') {
    body.debrief = typeof b.debrief === 'boolean' ? b.debrief : String(b.debrief).slice(0, 8);
  }
  const r = await relay('POST', '/lab/run', body);
  res.status(r.status).json(r.data);
});

router.get('/status/:id', async (req, res) => {
  if (!/^[a-f0-9]{6,32}$/.test(req.params.id)) {
    return res.status(400).json({ error: 'Bad job id' });
  }
  const r = await relay('GET', `/lab/status/${req.params.id}`);
  res.status(r.status).json(r.data);
});

module.exports = router;
module.exports.makeRelay = makeRelay;
module.exports.setRelayForTests = setRelayForTests;
module.exports.answerFor = answerFor;
module.exports.FAILURE_DETAIL = FAILURE_DETAIL;

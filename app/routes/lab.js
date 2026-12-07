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

function relay(method, path, body) {
  return new Promise((resolve) => {
    const url = `${BOT_API_URL}${path}`;
    const mod = url.startsWith('https:') ? https : http;
    const payload = body ? JSON.stringify(body) : null;
    const req = mod.request(url, {
      method,
      timeout: 15000,
      headers: payload ? { 'Content-Type': 'application/json' } : {},
    }, (res) => {
      let d = '';
      res.on('data', c => d += c);
      res.on('end', () => {
        try { resolve({ status: res.statusCode, data: JSON.parse(d) }); }
        catch (e) { resolve({ status: 502, data: { error: 'Bad bridge response' } }); }
      });
    });
    req.on('timeout', () => { req.destroy(); resolve({ status: 504, data: { error: 'Bridge timeout' } }); });
    req.on('error', () => resolve({
      status: 503,
      data: { error: 'lab_bridge_offline', detail: 'The Strategy Lab needs the bot analysis bridge (api_bridge.py on the bot host).' },
    }));
    if (payload) req.write(payload);
    req.end();
  });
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
  // The ATR exits a card was measured with (Safe Scalper's stop and target).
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

"""
RUNECLAW API Bridge -- FastAPI server exposing trading engine endpoints.

Endpoints:
  GET  /health              - Engine health + uptime
  POST /scan                - Batch scan universe for signals + indicators
  POST /analyze             - Analyze a specific signal via AI analyzer
  GET  /portfolio           - Portfolio snapshot + open positions
  POST /confirm             - Confirm a pending trade idea
  POST /portfolio/close/{symbol} - Close an open position
  GET  /risk/status         - Risk engine state + circuit breaker
  GET  /blackswan           - Black swan detector status
  GET  /patterns/{symbol}   - Chart + candlestick pattern detection
  GET  /parity              - Live vs backtest parity (counts and ratios, no dollars)
  GET  /attestation         - Attestation public key + audit-chain verification
  GET  /redteam             - Risk-engine red-team summary (cached, one run at a time)
  WS   /ws/telemetry        - Orderbook metrics + risk alerts (token auth, bounded)
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Optional

import numpy as np
from fastapi import FastAPI, HTTPException, Depends, Security, Request, WebSocket
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse  # noqa: F401 (FileResponse kept for future static routes)
from pydantic import BaseModel

from bot.config import CONFIG
from bot.core.engine import RuneClawEngine
from bot.api.auth_routes import auth_router
from bot.utils.client_ip import client_ip
from bot.web import ops_reads, telemetry_stream
from bot.api.lab import lab_router
from bot.api.patterns import patterns_router
from bot.core.chart_patterns import scan_all_chart_patterns
from bot.core.analyzer import _detect_candlestick_patterns
from bot.utils.models import (
    MarketSignal,
    TradeIdea,
)

# ── Universe ─────────────────────────────────────────────────────
# A FIXED list used by THIS bridge's own /scan endpoint. It is not the
# engine's trading universe: that one is built each cycle from a
# volume-filtered ticker sweep and capped by TOP_MOVERS_COUNT, so the two
# numbers routinely differ — 70 here against 161 live, on 2026-07-29.
#
# The count is deliberately not written in prose. The comment said "66" while
# the list held 70, and /health reported it as a bare `universe_size`, which
# reads as THE universe. Both fed a live diagnosis: the engine's analyze phase
# was timing out and the 70 was taken as the symbol count it was working
# through. It was not.
UNIVERSE: list[str] = [
    # Majors
    "BTC/USDT", "ETH/USDT",
    # Alt L1s
    "SOL/USDT", "AVAX/USDT", "ADA/USDT", "DOT/USDT", "NEAR/USDT",
    "SUI/USDT", "APT/USDT", "ATOM/USDT", "TON/USDT", "HBAR/USDT",
    "TRX/USDT", "FTM/USDT", "SEI/USDT", "INJ/USDT",
    # L2 / Scaling
    "POL/USDT", "ARB/USDT", "OP/USDT", "STRK/USDT", "IMX/USDT",
    "MANTA/USDT",
    # DeFi
    "LINK/USDT", "UNI/USDT", "AAVE/USDT", "MKR/USDT", "SNX/USDT",
    "CRV/USDT", "DYDX/USDT", "LDO/USDT", "PENDLE/USDT", "JUP/USDT",
    "JTO/USDT",
    # Meme
    "DOGE/USDT", "SHIB/USDT", "PEPE/USDT", "FLOKI/USDT", "WIF/USDT",
    "BONK/USDT", "BRETT/USDT", "MEME/USDT",
    # AI / Compute
    "RENDER/USDT", "FET/USDT", "TAO/USDT", "ARKM/USDT",
    # Infra / Oracle
    "PYTH/USDT", "TIA/USDT", "DYM/USDT", "ALT/USDT",
    # Gaming / Metaverse
    "GALA/USDT", "AXS/USDT", "SAND/USDT", "MANA/USDT", "PIXEL/USDT",
    # Exchange tokens
    "BNB/USDT", "OKB/USDT", "CRO/USDT",
    # Storage / Data
    "FIL/USDT", "AR/USDT",
    # Solana ecosystem extras
    "RAY/USDT", "ORCA/USDT", "HNT/USDT", "W/USDT", "DRIFT/USDT",
    # Cross-chain
    "RUNE/USDT", "STX/USDT",
    # Privacy
    "XMR/USDT",
    # Misc
    "XRP/USDT", "LTC/USDT", "ETC/USDT",
]

# ── Globals ──────────────────────────────────────────────────────
engine: RuneClawEngine | None = None
_start_time: float = 0.0

# Rate-limit: max concurrent exchange requests
_EXCHANGE_SEMAPHORE = asyncio.Semaphore(5)
_SCAN_BATCH_SIZE = 10

# SEC-H4: In-memory rate limiter for API endpoints
#
# NOTE: this limiter is in-process and per-worker — it is best-effort only. For
# multi-worker / multi-replica deployments, rate limiting should move to the
# reverse proxy or a shared store (Redis is already provisioned in
# docker-compose.yml) so a single budget is enforced across all workers.
_rate_limits: dict[str, list[float]] = defaultdict(list)
_RATE_LIMIT = 30  # requests per minute per client IP

# RC-AUD-012 / H1: client-IP derivation moved to bot/utils/client_ip.py.
#
# It lived here and `bot/api/auth_routes.py` — mounted into THIS app at
# /auth — never called it, reading `request.client.host` straight. So the
# 30/min API limiter had the anti-spoof walk and the failed-login lockout did
# not, which is the wrong way round: one throttles scans, the other stands
# between a password list and an account.
#
# The walk also trusted X-Forwarded-For whenever TRUSTED_PROXY was non-empty
# without checking that the PEER was that proxy, and production ran uvicorn
# with --forwarded-allow-ips='*' so `request.client.host` was already the
# attacker's leftmost XFF entry. See that module's docstring.
def _client_ip(request: Request) -> str:
    """Deprecated alias — kept so existing call sites and tests keep working."""
    return client_ip(request)


def _check_rate_limit(client_ip: str) -> bool:
    """Return True if the request is allowed, False if rate-limited."""
    now = time.time()
    _rate_limits[client_ip] = [t for t in _rate_limits[client_ip] if now - t < 60]
    if len(_rate_limits[client_ip]) >= _RATE_LIMIT:
        return False
    _rate_limits[client_ip].append(now)
    # Prune stale entries to prevent unbounded memory growth
    if len(_rate_limits) > 1000:
        stale = [ip for ip, ts in _rate_limits.items()
                 if not ts or now - ts[-1] > 120]
        for ip in stale:
            del _rate_limits[ip]
    return True


async def _require_rate_limit(request: Request) -> None:
    """FastAPI dependency that enforces per-IP rate limiting."""
    client_ip = _client_ip(request)  # RC-AUD-012: trusted-proxy-aware
    if not _check_rate_limit(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Max 30 requests per minute.",
        )

# SEC-H3 FIX: strict symbol format validator for API entry points.
_SYMBOL_RE = re.compile(r'^[A-Z0-9]{1,15}(/[A-Z0-9]{1,15})?$')


# ── Helpers ──────────────────────────────────────────────────────

def _ema(arr: np.ndarray, period: int) -> np.ndarray:
    """Exponential moving average."""
    out = np.full_like(arr, np.nan)
    if len(arr) < period:
        return out
    out[period - 1] = np.mean(arr[:period])
    k = 2.0 / (period + 1)
    for i in range(period, len(arr)):
        out[i] = arr[i] * k + out[i - 1] * (1 - k)
    return out


def _rsi(closes: np.ndarray, period: int = 14) -> float:
    """Compute latest RSI value."""
    if len(closes) < period + 1:
        return 50.0
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = np.mean(gains[:period])
    avg_loss = np.mean(losses[:period])
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - 100.0 / (1.0 + rs), 2)


def _atr(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int = 14) -> float:
    """Average True Range (latest value)."""
    if len(closes) < period + 1:
        return 0.0
    tr = np.maximum(highs[1:] - lows[1:],
                    np.maximum(np.abs(highs[1:] - closes[:-1]),
                               np.abs(lows[1:] - closes[:-1])))
    return float(np.mean(tr[-period:]))


def _confluence_score(rsi: float, ema_short: float, ema_long: float,
                      price: float, vol_ratio: float) -> dict:
    """Directional confluence scoring from basic indicators.

    Note: This is a simplified 5-indicator model used by the /scan API endpoint.
    The full 10/11-voter confluence model runs inside the AI analyzer (bot/core/analyzer.py).
    """
    bullish = 0
    bearish = 0
    total = 5
    signals = []

    # RSI
    if rsi < 30:
        bullish += 1
        signals.append("RSI oversold (bullish)")
    elif rsi > 70:
        bearish += 1
        signals.append("RSI overbought (bearish)")

    # EMA crossover
    if not np.isnan(ema_short) and not np.isnan(ema_long):
        if ema_short > ema_long:
            bullish += 1
            signals.append("EMA9 > EMA21 (bullish)")
        else:
            bearish += 1
            signals.append("EMA9 < EMA21 (bearish)")

    # Price vs EMA
    if not np.isnan(ema_long):
        if price > ema_long:
            bullish += 1
            signals.append("Price > EMA21 (bullish)")
        else:
            bearish += 1
            signals.append("Price < EMA21 (bearish)")

    # Volume spike
    if vol_ratio > 1.5:
        bullish += 1  # volume confirms momentum direction
        signals.append(f"Volume spike {vol_ratio:.1f}x")

    # Momentum (RSI outside neutral zone)
    if rsi < 40:
        bullish += 1
        signals.append("RSI bearish-to-neutral momentum")
    elif rsi > 60:
        bearish += 1
        signals.append("RSI bullish-to-neutral momentum")
    else:
        signals.append("RSI neutral — no momentum edge")

    # Directional score: positive = bullish, negative = bearish
    direction = "BULLISH" if bullish > bearish else "BEARISH" if bearish > bullish else "NEUTRAL"
    conviction = max(bullish, bearish)

    return {
        "score": round(conviction / max(total, 1), 2),
        "bullish": bullish,
        "bearish": bearish,
        "direction": direction,
        "total": total,
        "signals": signals,
    }


async def _fetch_ohlcv(symbol: str, timeframe: str = "1h", limit: int = 100) -> list | None:
    """Fetch OHLCV with rate limiting. Returns None on failure."""
    if engine is None: raise HTTPException(status_code=503, detail="Engine not initialized")
    async with _EXCHANGE_SEMAPHORE:
        try:
            exchange = await engine.get_exchange()
            ohlcv = await exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
            # Closed bars only (audit): /scan and /analyze read closes[-1],
            # and an in-progress bar made the dashboard repaint intrabar and
            # disagree with the engine/executor, which analyze closed bars.
            if ohlcv:
                from bot.utils.candles import drop_forming_candle
                ohlcv = drop_forming_candle(ohlcv, timeframe)
            return ohlcv
        except Exception:
            return None


# ── Request / Response models ────────────────────────────────────

class ScanRequest(BaseModel):
    timeframe: str = "1h"
    limit: int = 100
    symbols: list[str] | None = None  # None = full universe

class AnalyzeRequest(BaseModel):
    symbol: str
    timeframe: str = "1h"
    limit: int = 100

class ConfirmRequest(BaseModel):
    trade_id: str
    asset: str
    direction: str  # "LONG" or "SHORT"
    entry_price: float
    stop_loss: float
    take_profit: float
    confidence: float = 0.7
    reasoning: str = "Manual confirmation via API"

class ChatRequest(BaseModel):
    question: str
    lang: str = ""   # reply language, a BCP-47 tag; "" keeps the default


# ── Lifespan ─────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global engine, _start_time
    # The guard, however this app was started. `python api_bridge.py` asks it
    # below before uvicorn imports the module; the Docker image and compose
    # file run `uvicorn api_bridge:app`, which never reaches that block, so a
    # bridge started there with a mainnet signing key in its `.env` served
    # (audit, 2026-11-07). Every uvicorn start runs this lifespan before the
    # first request, and the engine is not built until the guard has passed.
    from bot.web.mainnet_guard import refuse_server_start
    refuse_server_start()
    engine = RuneClawEngine()
    # A READER of the bot's state, never a writer: this process shares the
    # bot's data directory, and its saves stamped a stale copy of the
    # operator's breaker over the bot's (`detach_state_persistence`).
    engine.detach_state_persistence()
    _start_time = time.time()
    yield
    # Cleanup: stop the telemetry readers, then close the exchange connection
    if _telemetry_feeds is not None:
        await _telemetry_feeds.stop_all()
    try:
        ex = await engine.get_exchange()
        if ex is not None:
            await ex.close()
    except Exception:
        pass


# ── App ──────────────────────────────────────────────────────────

app = FastAPI(
    title="RUNECLAW API Bridge",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,       # Disable Swagger UI (F-08)
    redoc_url=None,       # Disable ReDoc (F-08)
    openapi_url=None,     # Disable OpenAPI schema (F-09)
)

# RC-AUD-003: default to same-origin (no cross-origin) instead of "*".
# Operators who need cross-origin access set DASHBOARD_CORS_ORIGIN explicitly.
_cors_env = os.getenv("DASHBOARD_CORS_ORIGIN", os.getenv("CORS_ORIGINS", "")).strip()
_allowed_origins = [o.strip() for o in _cors_env.split(",") if o.strip()]

# Credentials ride only on a single, non-wildcard origin — the browser refuses
# `Allow-Origin: *` with credentials, and echoing one of several origins back
# is a decision this middleware cannot make safely on its own.
#
# SAY SO when it turns them off. Configuring a second origin silently disables
# credentialed requests, and the symptom — "login works from A, and adding B
# broke it" — points at CORS in general rather than at this line.
_allow_credentials = len(_allowed_origins) == 1 and _allowed_origins[0] != "*"
if _allowed_origins and not _allow_credentials:
    print(
        f"CORS: {len(_allowed_origins)} origins configured ({', '.join(_allowed_origins)}) "
        f"— credentialed cross-origin requests are DISABLED. Credentials require "
        f"exactly one non-wildcard origin.")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

# Mount auth routes for multi-user registration / login / link flow
app.include_router(auth_router, prefix="/auth", tags=["auth"])
# Strategy Lab: frozen-snapshot backtests for the web dashboard (bounded,
# single-job, subprocess-isolated — see bot/api/lab.py).
app.include_router(lab_router, tags=["lab"])
# Pattern signals: the strategy lab's paper feed, read and checked, for the
# website's Patterns tab. Two GETs under /chartpatterns/, nothing writes
# (bot/api/patterns.py); the website applies PATTERN_SIGNALS_ENABLED and the
# admin preview. /patterns/{symbol} below is Deep Scan's, a different thing.
app.include_router(patterns_router, tags=["patterns"])

# ── Auth dependency for state-changing endpoints ────────────────
_DASHBOARD_TOKEN = os.getenv("DASHBOARD_TOKEN", "")
_security = HTTPBearer(auto_error=False)

async def require_dashboard_token(
    credentials: HTTPAuthorizationCredentials = Security(_security),
) -> str:
    """Validate bearer token on state-changing endpoints."""
    if not _DASHBOARD_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="DASHBOARD_TOKEN not configured — state-changing endpoints disabled",
        )
    # AUDIT FIX: constant-time comparison to prevent timing attacks
    import hmac as _hmac
    if credentials is None or not _hmac.compare_digest(credentials.credentials, _DASHBOARD_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid or missing bearer token")
    return credentials.credentials


# ── Endpoints ────────────────────────────────────────────────────

def _bot_breaker_fields() -> dict:
    """What this process can say about whether the BOT is halted.

    THIS WAS THE BRIDGE'S OWN ENGINE, NOT THE BOT'S. `entry_gate(engine)` and
    `engine.risk.circuit_breaker_active` read the copy this process loaded at
    startup, and the bridge runs no trading loop, so nothing ever changed it.
    Driven: the bot's streak breaker tripped, and /health -- "THE surface the
    operator checked during the 2026-07-29 incident", in its own words below
    -- read `circuit_breaker_active: false` with nothing blocking trading.
    The fix routed through `entry_gate` was aimed at the wrong process.

    The breaker comes from what the bot SAVED (`persisted_breaker`), with the
    time it saved it. `trading_gate_unknown` is True on every answer, and
    that is the measurement, not a hedge: the warning-rate breaker and the
    venue-authentication halt live in the bot's memory, so "nothing blocking"
    read from here is never a complete all-clear. `trading_gate_scope` says
    which half was read. Never raises.
    """
    from bot.core.persisted_breaker import (
        UNSAVED_GATES,
        blocked_by,
        read_persisted_breaker,
    )
    scope = (f"the bot's saved circuit breaker only; {UNSAVED_GATES} are "
             "held in the bot's memory and cannot be read from this process")
    if engine is None:
        return {"trading_blocked_by": "", "trading_gate_unknown": True,
                "trading_gate_scope": scope}
    try:
        r = read_persisted_breaker(getattr(engine, "_combined_state_file", None))
    except Exception:
        r = {"state": "unreadable"}
    out: dict = {
        "circuit_breaker_read": r["state"],
        "trading_blocked_by": blocked_by(r),
        "trading_gate_unknown": True,
        "trading_gate_scope": scope,
    }
    if r["state"] == "read":
        out["circuit_breaker_active"] = r["circuit_open"]
        out["consecutive_losses"] = r["consecutive_losses"]
        if r["saved_at"]:
            out["circuit_breaker_saved_at"] = r["saved_at"]
    return out


@app.get("/health")
async def health():
    # ENGINE-DERIVED FIELDS ARE OMITTED WHEN THERE IS NO ENGINE.
    #
    # This dict already knew the rule twice over — `engine_universe_size` and
    # `analyze_capacity` below are left OUT rather than guessed, because "a zero
    # here would read as 'nothing to scan'", and `_bot_breaker_fields()`
    # above returns `trading_gate_unknown: True` rather than a fabricated ""
    # "which would read as 'trading is fine'". Two fields in between did the
    # opposite:
    #
    #     "circuit_breaker_active": ... if engine else False,
    #     "open_positions":         ... if engine else 0,
    #
    # so a bridge whose lifespan had not finished — or had failed — answered
    # 200 with status ok, breaker clear, zero positions. Healthy, trading, flat,
    # from a process with no engine at all. On the one surface this file's own
    # comments call "THE surface the operator checked during the 2026-07-29
    # incident".
    #
    # `/risk/status` takes the other honest route for the same data and raises
    # 503 "Engine not initialized". /health cannot: it has to stay answerable in
    # order to report WHY. So it omits, and says so in `engine`.
    _ready = engine is not None
    return {
        # "ok" is a claim about this whole bridge, not about its HTTP listener.
        # A monitor that goes red while the engine is missing is right to.
        "status": "ok" if _ready else "degraded",
        "engine": "ready" if _ready else "absent",
        # Absent rather than 0: an uptime of zero reads as "just started",
        # which is a measurement, and the honest answer is that nothing has
        # recorded a start.
        **({"uptime_seconds": round(time.time() - _start_time, 1)}
           if _start_time else {}),
        "simulation_mode": CONFIG.simulation_mode,
        # circuit_breaker_active covers daily_loss/drawdown/streak/manual and
        # NOT the warning-rate breaker, so it read "clear" while that breaker
        # was rejecting live trades; `trading_blocked_by` answers the question
        # the narrow one was being read as. Both used to be computed here --
        # the second through `entry_gate`, "or the divergence just moves to
        # HTTP" -- over THIS PROCESS's engine, which is a copy of the bot's
        # and runs no trading loop, so the divergence was already on HTTP.
        # They are the bot's SAVED breaker now (`_bot_breaker_fields`), with
        # `trading_gate_unknown` naming the two gates no other process can
        # read. `open_positions` is gone for the same reason: it counted this
        # process's copy of the paper book, which the live-only bot never
        # updates, so "0" read as a flat account beside real positions.
        **_bot_breaker_fields(),
        # Named for what it IS. `universe_size` alone read as the engine's
        # trading universe and was used that way in a live diagnosis; it is
        # this bridge's own fixed /scan list and nothing else.
        "bridge_scan_universe_size": len(UNIVERSE),
        # The number people actually mean: how many signals the engine's last
        # analyze batch was working through. Absent rather than guessed when
        # no batch has run yet — a zero here would read as "nothing to scan".
        **({"engine_universe_size": _engine_universe_size(engine)}
           if _engine_universe_size(engine) is not None else {}),
        # Whether the analyze phase can actually finish the universe it was
        # handed, from the last batch's MEASURED throughput. Absent until a
        # batch has run — a forecast off a guessed rate is a fabricated
        # number. `shortfall` is how many signals will not be looked at.
        **({"analyze_capacity": _analyze_capacity(engine)}
           if _analyze_capacity(engine) is not None else {}),
        # Which of the proactive monitor's checks are DOWN -- raising every
        # tick, their alerts not being raised. Omitted when no monitor is
        # attached; an empty list is the monitor answering "all ran".
        **({"monitor_checks_down": _monitor_checks_down(engine)}
           if _monitor_checks_down(engine) is not None else {}),
        # What the brain has cost since this process started. Tokens are
        # MEASURED (reported by the provider); `cost_usd` appears only when
        # the operator supplied $/1M rates, because a hardcoded price table
        # is a stale number wearing the authority of a measured one.
        "llm_usage": _llm_usage(),
    }


def _llm_usage() -> dict:
    """Measured LLM token usage. Empty dict if the accountant is unavailable."""
    try:
        from bot.llm import usage as _u
        return _u.snapshot()
    except Exception:
        return {}


def _analyze_capacity(engine) -> "dict | None":
    """Forecast for the analyze batch in flight, or None when unmeasured.

    None rather than a zeroed shape: the phase timed out 37 times in a row and
    the operator had to reconstruct the arithmetic by hand. A placeholder
    would read as "measured, and fine".
    """
    try:
        cap = getattr(engine, "_analyze_capacity", None) if engine else None
        return cap if isinstance(cap, dict) else None
    except Exception:
        return None


def _monitor_checks_down(engine) -> "list | None":
    """Names of the proactive monitor's checks that are currently down.

    None when there is nothing to ask -- no engine, no monitor attached, or a
    monitor that could not answer -- and the field is OMITTED, the same rule
    as every engine-derived field here. An empty list is a real reading:
    the monitor was asked and every check ran on its last pass. The monitor
    isolates each check and counts the ones that raise; before that, a check
    that raised every tick silenced every alert with nothing saying so.
    """
    try:
        mon = getattr(engine, "_proactive_monitor", None) if engine else None
        if mon is None:
            return None
        return sorted(str(k) for k in mon.check_failures())
    except Exception:
        return None


def _engine_universe_size(engine) -> "int | None":
    """How many signals the engine's most recent analyze batch covered.

    None when no batch has run — absent is not zero, and a zero on a health
    endpoint reads as "there is nothing to scan" rather than "not measured
    yet". Fail-open: any error yields None and the field is omitted.
    """
    try:
        prog = getattr(engine, "_analyze_progress", None)
        if isinstance(prog, dict) and prog.get("of"):
            return int(prog["of"])
    except Exception:
        pass
    return None


@app.post("/scan")
async def scan(req: ScanRequest, _rl: None = Depends(_require_rate_limit)):
    """Batch-scan universe symbols for signals and indicators."""
    if engine is None: raise HTTPException(status_code=503, detail="Engine not initialized")
    symbols = req.symbols or UNIVERSE

    # SEC-H3 FIX: validate any user-supplied symbols
    if req.symbols:
        for sym in req.symbols:
            if not _SYMBOL_RE.match(sym):
                raise HTTPException(status_code=400, detail=f"Invalid symbol format: '{sym}'")

    results: list[dict] = []
    errors: list[str] = []

    # Process in batches
    for batch_start in range(0, len(symbols), _SCAN_BATCH_SIZE):
        batch = symbols[batch_start : batch_start + _SCAN_BATCH_SIZE]
        tasks = [_scan_single(sym, req.timeframe, req.limit) for sym in batch]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)
        for sym, res in zip(batch, batch_results):
            if isinstance(res, Exception):
                errors.append(f"{sym}: {res}")
            elif res is not None:
                results.append(res)

    # Sort by confluence score descending
    results.sort(key=lambda r: r.get("confluence", {}).get("score", 0), reverse=True)
    return {
        "count": len(results),
        "errors": len(errors),
        "symbols_scanned": len(symbols),
        "results": results,
    }


async def _scan_single(symbol: str, timeframe: str, limit: int) -> dict | None:
    """Scan a single symbol: fetch OHLCV, compute indicators, detect patterns."""
    ohlcv = await _fetch_ohlcv(symbol, timeframe, limit)
    if not ohlcv or len(ohlcv) < 20:
        return None

    candles = np.array(ohlcv)
    opens = candles[:, 1].astype(float)
    highs = candles[:, 2].astype(float)
    lows = candles[:, 3].astype(float)
    closes = candles[:, 4].astype(float)
    volumes = candles[:, 5].astype(float)

    price = float(closes[-1])
    rsi_val = _rsi(closes)
    ema9 = _ema(closes, 9)
    ema21 = _ema(closes, 21)
    atr_val = _atr(highs, lows, closes)

    # Volume ratio: current vs 20-bar average
    vol_avg = float(np.mean(volumes[-20:])) if len(volumes) >= 20 else float(np.mean(volumes))
    vol_ratio = float(volumes[-1] / vol_avg) if vol_avg > 0 else 1.0

    confluence = _confluence_score(rsi_val, float(ema9[-1]), float(ema21[-1]), price, vol_ratio)

    # Chart patterns
    try:
        chart_pats = scan_all_chart_patterns(
            opens, highs, lows, closes, lookback=5, volumes=volumes,
        )
    except Exception:
        chart_pats = []

    return {
        "symbol": symbol,
        "price": round(price, 6),
        "indicators": {
            "rsi_14": rsi_val,
            "ema_9": round(float(ema9[-1]), 6) if not np.isnan(ema9[-1]) else None,
            "ema_21": round(float(ema21[-1]), 6) if not np.isnan(ema21[-1]) else None,
            "atr_14": round(atr_val, 6),
            "volume_ratio": round(vol_ratio, 2),
        },
        "confluence": confluence,
        "chart_patterns": chart_pats[:5],  # top 5 by confidence
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/analyze")
async def analyze(req: AnalyzeRequest, _token: str = Depends(require_dashboard_token), _rl: None = Depends(_require_rate_limit)):
    """Run the full AI analyzer pipeline on a symbol."""
    if engine is None: raise HTTPException(status_code=503, detail="Engine not initialized")

    # SEC-H3 FIX: validate symbol before it reaches CCXT/LLM
    if not _SYMBOL_RE.match(req.symbol):
        raise HTTPException(status_code=400, detail="Invalid symbol format. Expected e.g. 'BTC/USDT'.")

    # 1. Fetch OHLCV
    ohlcv = await _fetch_ohlcv(req.symbol, req.timeframe, req.limit)
    if not ohlcv or len(ohlcv) < 20:
        raise HTTPException(status_code=400, detail=f"Insufficient OHLCV data for {req.symbol}")

    candles = np.array(ohlcv)
    closes = candles[:, 4].astype(float)
    price = float(closes[-1])

    # 2. Compute real values from OHLCV (not placeholders)
    change_pct_24h = ((price - float(closes[0])) / float(closes[0]) * 100) if float(closes[0]) > 0 else 0.0
    vol_avg = float(np.mean(candles[-20:, 5])) if len(candles) >= 20 else float(np.mean(candles[:, 5]))
    vol_current = float(candles[-1, 5])
    vol_spike = vol_current > vol_avg * 1.5

    signal = MarketSignal(
        symbol=req.symbol,
        price=price,
        change_pct_24h=round(change_pct_24h, 2),
        volume_usd_24h=vol_current,
        volume_spike=vol_spike,
        momentum_score=round((_rsi(closes) - 50) / 50, 2),  # normalize RSI to [-1, 1]
    )

    # 3. Get order flow (optional)
    of_signal = None
    try:
        exchange = await engine.get_exchange()
        of_signal = await engine.order_flow.analyze(exchange, req.symbol)
    except Exception:
        pass

    # 4. Run analyzer
    try:
        # The timeframe that was FETCHED. Left out, a 4h request was analysed,
        # stamped and freshness-judged as "1h" (the parameter's default).
        idea: Optional[TradeIdea] = await engine.analyzer.analyze(
            signal, ohlcv, order_flow=of_signal, timeframe=req.timeframe
        )
    except Exception as exc:
        # RC-AUD-013: log full error server-side; return a generic message so
        # exchange/library internals are not echoed to the client.
        import logging
        logging.getLogger("api_bridge").error("Analyzer error for %s: %s", req.symbol, exc)
        raise HTTPException(status_code=500, detail="Analyzer error (logged server-side)")

    if idea is None:
        return {"symbol": req.symbol, "idea": None, "reason": "Analyzer returned no trade idea"}

    # 5. Risk check
    highs = candles[:, 2].astype(float)
    lows = candles[:, 3].astype(float)
    atr_val = _atr(highs, lows, closes)
    risk_result = engine.risk.evaluate(idea, atr=atr_val)

    return {
        "symbol": req.symbol,
        "idea": idea.model_dump(mode="json"),
        "risk": {
            "verdict": risk_result.verdict.value,
            "reason": risk_result.reason,
            "position_size_usd": risk_result.position_size_usd,
            "checks_passed": risk_result.checks_passed,
            "checks_failed": risk_result.checks_failed,
        },
    }


@app.get("/portfolio")
async def portfolio(_token: str = Depends(require_dashboard_token)):
    """Return portfolio snapshot and open positions."""
    if engine is None: raise HTTPException(status_code=503, detail="Engine not initialized")
    snap = engine.portfolio.snapshot()
    positions = [p.model_dump(mode="json") for p in engine.portfolio.open_positions]
    return {
        "snapshot": snap.model_dump(mode="json"),
        "positions": positions,
    }


_NOT_THE_BOOK = (
    "This process's paper book is a copy loaded when the API bridge started; "
    "the trading bot never reads it, and the bot is live-only. Saving that "
    "copy also wrote this process's stale risk state over the bot's.")


@app.post("/confirm")
async def confirm_trade(req: ConfirmRequest, _token: str = Depends(require_dashboard_token), _rl: None = Depends(_require_rate_limit)):
    """REFUSES. It opened a position in this process's copy of the operator's
    paper book and answered "confirmed". Nothing the bot reads ever saw it,
    and the save that followed stamped the bridge's stale breaker over the
    bot's (`RuneClawEngine.detach_state_persistence`). With that save gone it
    would be a door that does nothing and says it did, so it says what is
    true instead."""
    return JSONResponse(status_code=410, content={
        "ok": False, "status": "refused",
        "message": "Nothing was opened. " + _NOT_THE_BOOK})


@app.post("/portfolio/close/{symbol}")
async def close_position(symbol: str, _token: str = Depends(require_dashboard_token), _rl: None = Depends(_require_rate_limit)):
    """REFUSES, as `/confirm` does and for the same reason: this closed a
    position in a copy of the paper book no process reads, and its save is
    the one that was driven erasing a breaker the bot had tripped."""
    return JSONResponse(status_code=410, content={
        "ok": False, "status": "refused",
        "message": "Nothing was closed. " + _NOT_THE_BOOK})


@app.get("/risk/status")
async def risk_status(_token: str = Depends(require_dashboard_token)):
    """The bot's saved breaker, and the configured limits.

    Every figure here used to be this process's own engine: its breaker copy
    from startup, its warning-rate flag, and `stats` / `rejection_history`
    counting the evaluations THIS process ran. None described the bot. The
    breaker is the bot's saved one now (`_bot_breaker_fields`); the
    warning-rate flag and the bridge's own evaluation counters are gone
    rather than relabelled, because nothing here can read the bot's."""
    if engine is None: raise HTTPException(status_code=503, detail="Engine not initialized")
    return {
        **_bot_breaker_fields(),
        "config": {
            "min_confidence": CONFIG.risk.min_confidence,
            "max_open_positions": CONFIG.risk.max_open_positions,
            "max_drawdown_pct": CONFIG.risk.max_drawdown_pct,
            "cooldown_after_loss_seconds": CONFIG.risk.cooldown_after_loss_seconds,
            "max_daily_loss_pct": CONFIG.risk.max_daily_loss_pct,
        },
    }


@app.get("/blackswan")
async def blackswan_status():
    """Black swan detector status — returns latest anomaly alerts if available."""
    if engine is None: raise HTTPException(status_code=503, detail="Engine not initialized")
    try:
        from bot.core.black_swan import AnomalyType
        detector = getattr(engine, 'black_swan', None)
        if detector is None:
            return {
                "status": "not_initialized",
                "alerts": [],
                "note": "Black swan detector not initialized in current engine configuration.",
            }
        # `active_alerts`, not `recent_alerts` — BlackSwanDetector has no
        # attribute by that name and never did, so the getattr default silently
        # returned [] and this endpoint reported "monitoring" with zero alerts
        # no matter what the detector had found. Until now it could not be
        # noticed, because `engine.black_swan` did not exist either and the
        # branch above returned first, every time. Two dead layers, each hiding
        # the next.
        alerts = list(getattr(detector, 'active_alerts', []))
        return {
            "status": "active" if alerts else "monitoring",
            "alerts": [a.model_dump(mode="json") if hasattr(a, 'model_dump') else a for a in alerts[-10:]],
            # Enumerated from the enum rather than retyped, so a new anomaly
            # type cannot be added to the detector and missed here.
            "anomaly_types": [t.value for t in AnomalyType],
            "halt_recommended": bool(getattr(detector, 'halt_recommended', False)),
            "note": ("Observation only — the engine does not auto-halt on anomalies. "
                     "halt_recommended is the detector's advice, not an action taken."),
        }
    except Exception:
        return {
            "status": "error",
            "alerts": [],
            "note": "Black swan detector encountered an error.",
        }


# ── WHY EACH OF THESE TAKES THE SYMBOL TWO WAYS ────────────────────────────
#
# A symbol in this product is `BTC/USDT` — it contains a slash. As a PATH
# segment it has to travel percent-encoded (`BTC%2FUSDT`), and the edge in
# front of this process decodes `%2F` back to `/` BEFORE it matches a path,
# so the request arrives as `/insight/BTC/USDT`, matches no route, and is
# answered by whatever the edge falls through to. Measured against the live
# tunnel on 2026-09-13: `/patterns/BTCUSDT` answered 200 with a real read,
# `/patterns/BTC%2FUSDT` answered the WEBSITE'S HTML 404 — the bridge never
# saw it. `app/routes/insight.js` had already learned this for its own
# inbound edge and says so in a comment; the lesson was not carried to the
# call it makes OUTBOUND to here, which is the surface that broke.
#
# So the symbol may also arrive as a QUERY param, where a slash is ordinary.
# The path form stays for callers already using it — inside the compose
# network there is no edge and it works fine.
#
@app.get("/patterns")
@app.get("/patterns/{symbol}")
async def patterns(symbol: str = "", timeframe: str = "1h", limit: int = 100, _rl: None = Depends(_require_rate_limit)):
    """Detect chart patterns and candlestick patterns for a symbol."""
    if engine is None: raise HTTPException(status_code=503, detail="Engine not initialized")

    # SEC-H3 FIX: validate symbol before it reaches CCXT
    if not _SYMBOL_RE.match(symbol):
        raise HTTPException(status_code=400, detail="Invalid symbol format.")

    ohlcv = await _fetch_ohlcv(symbol, timeframe, limit)
    # Repaint guard (audit fix): drop the in-progress candle so a mid-bar
    # "doji"/"hammer" shown on the dashboard can't vanish at bar close.
    if ohlcv:
        from bot.utils.candles import drop_forming_candle
        ohlcv = drop_forming_candle(ohlcv, timeframe)
    if not ohlcv or len(ohlcv) < 20:
        raise HTTPException(status_code=400, detail=f"Insufficient data for {symbol}")

    candles = np.array(ohlcv)
    opens = candles[:, 1].astype(float)
    highs = candles[:, 2].astype(float)
    lows = candles[:, 3].astype(float)
    closes = candles[:, 4].astype(float)
    volumes = candles[:, 5].astype(float)

    # Chart patterns (geometric)
    try:
        chart_pats = scan_all_chart_patterns(
            opens, highs, lows, closes, lookback=5, volumes=volumes,
        )
    except Exception:
        chart_pats = []

    # Candlestick patterns
    try:
        candle_pats = _detect_candlestick_patterns(opens, highs, lows, closes)
    except Exception:
        candle_pats = {}

    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "candle_count": len(ohlcv),
        "chart_patterns": chart_pats,
        "candlestick_patterns": candle_pats,
        "price": round(float(closes[-1]), 6),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ── Emergency halt ──────────────────────────────────────────────

# Same two-way symbol as /patterns above, for the same measured reason.
@app.get("/insight")
@app.get("/insight/{symbol}")
async def insight(symbol: str = "", timeframe: str = "1h", limit: int = 200,
                  _rl: None = Depends(_require_rate_limit)):
    """Consolidated decision picture for the dashboard: scored S/R levels,
    FVGs, liquidity pools, premium/discount, regime, the signed per-voter
    confluence breakdown, tape CVD and gate telemetry — the same inputs the
    bot trades off, not a parallel implementation."""
    if engine is None: raise HTTPException(status_code=503, detail="Engine not initialized")
    if not _SYMBOL_RE.match(symbol):
        raise HTTPException(status_code=400, detail="Invalid symbol format.")

    ohlcv = await _fetch_ohlcv(symbol, timeframe, limit)
    if ohlcv:
        from bot.utils.candles import drop_forming_candle
        ohlcv = drop_forming_candle(ohlcv, timeframe)
    if not ohlcv or len(ohlcv) < 40:
        raise HTTPException(status_code=400, detail=f"Insufficient data for {symbol}")

    candles = np.array(ohlcv, dtype=float)
    times, opens = candles[:, 0], candles[:, 1]
    highs, lows = candles[:, 2], candles[:, 3]
    closes, volumes = candles[:, 4], candles[:, 5]

    from bot.core.analyzer import Analyzer
    from bot.core.levels import gather_levels
    from bot.core.smc import equal_level_pools, find_fvgs, premium_discount
    from bot.core.volume_profile import compute_volume_profile
    from bot.utils.models import MarketSignal

    ind = Analyzer._compute_indicators(highs, lows, closes, volumes,
                                       opens=opens, times=times)
    atr = float(ind.get("atr") or 0.0)
    vp = None
    try:
        vpr = compute_volume_profile(highs, lows, closes, volumes,
                                     current_price=float(closes[-1]))
        if vpr is not None:
            vp = {"poc": vpr.poc, "vah": vpr.vah, "val": vpr.val}
            ind["volume_profile"] = {**vp, "price_vs_poc": vpr.price_vs_poc,
                                     "in_value_area": vpr.price_in_value_area,
                                     "skew": vpr.profile_skew}
    except Exception:
        vp = None

    levels = gather_levels(highs, lows, closes, atr, times=times, vp=vp) if atr > 0 else []
    fvgs = find_fvgs(highs, lows, closes) if atr > 0 else []
    pools = equal_level_pools(highs, lows, atr) if atr > 0 else {"eqh": [], "eql": []}
    pd_pos = premium_discount(highs, lows, closes, window=min(100, len(closes)))

    sig = MarketSignal(symbol=symbol, price=float(closes[-1]),
                       change_pct_24h=float((closes[-1] - closes[-25]) / closes[-25] * 100)
                       if len(closes) > 25 and closes[-25] > 0 else 0.0,
                       volume_usd_24h=float(np.sum(volumes[-24:] * closes[-24:])))
    regime = engine.analyzer._detect_regime(ind, symbol)
    breakdown: list = []
    try:
        confluence = Analyzer._score_confluence(ind, regime, sig, breakdown=breakdown)
    except Exception:
        confluence = 0.5

    # Regime ribbon: the SAME detector the bot trades with, replayed at a
    # coarse stride over the window (each sample sees only bars up to its
    # own close — no lookahead). ~40 samples bounds the cost; the client
    # paints forward from each sample to the next.
    regime_series: list = []
    try:
        n_bars = len(closes)
        stride = max(5, n_bars // 40)
        for i in range(60, n_bars + 1, stride):
            ind_i = Analyzer._compute_indicators(
                highs[:i], lows[:i], closes[:i], volumes[:i],
                opens=opens[:i], times=times[:i])
            r_i = engine.analyzer._detect_regime(ind_i, symbol)
            regime_series.append({"t": int(times[i - 1]), "regime": r_i.value})
    except Exception:
        regime_series = []

    cvd = None
    try:
        tape = engine.ws_feed.get_cvd(symbol) if engine.ws_feed else None
        if tape:
            cvd = {"cum_delta_usd": tape["cum_delta_usd"],
                   "series": tape["series"][-120:],
                   "prices": tape["prices"][-120:],
                   "trades": tape["trades"], "age_sec": tape["age_sec"]}
    except Exception:
        cvd = None

    return {
        "symbol": symbol, "timeframe": timeframe,
        "price": float(closes[-1]), "atr": atr,
        "regime": regime.value, "regime_series": regime_series,
        "confluence": round(float(confluence), 4),
        "levels": [{"price": lv.price, "kind": lv.kind, "touches": lv.touches,
                    "score": round(lv.score, 2)} for lv in levels],
        "fvgs": [{"kind": g.kind, "top": g.top, "bottom": g.bottom,
                  "filled": g.filled} for g in fvgs],
        "pools": pools,
        "premium_discount": round(pd_pos, 4) if pd_pos is not None else None,
        "cvd": cvd,
        "votes": [{"name": n, "vote": round(float(v), 4),
                   "weight": round(float(w), 4)}
                  for n, v, w in breakdown if abs(w) > 1e-9],
        "gates": engine.risk.gate_stats() if hasattr(engine.risk, "gate_stats") else {},
        "risk_state": (engine.risk.streak_state()
                       if hasattr(engine.risk, "streak_state") else {}),
        "flow": (engine.risk.eval_stats()
                 if hasattr(engine.risk, "eval_stats") else {}),
    }


@app.post("/risk/halt")
async def risk_halt(_token: str = Depends(require_dashboard_token), _rl: None = Depends(_require_rate_limit)):
    """THIS PROCESS CANNOT HALT THE BOT, and it answered that it had.

    The bridge is a separate process with its own engine. The call was
    `engine.risk.emergency_halt` on THAT engine, and the answer was read back
    from the same one -- so it always said "Circuit breaker tripped". Driven:
    the bot's breaker stayed closed and it kept accepting entries, and the
    bot's next ordinary save wrote its own `circuit_open: false` over the
    halt, so a restarted bot came up NOT halted. The emergency stop reporting
    success on its own failure is the one thing its earlier fix -- reading
    the breaker back instead of returning a literal -- existed to end; that
    fix read back the right field from the wrong process.

    There is no operator-halt door in the bot that this process can reach
    (the website's Emergency stop is per-user and queued through the
    database), so it REFUSES, says nothing was halted, names the door that
    works, and reports the bot's breaker as the bot last saved it.
    """
    fields = _bot_breaker_fields()
    return JSONResponse(status_code=501, content={
        "ok": False,
        "halted": False,
        "closed_positions": False,
        **{k: fields[k] for k in ("circuit_breaker_read", "circuit_breaker_active",
                                  "circuit_breaker_saved_at") if k in fields},
        "message": ("Nothing was halted. This endpoint runs in the API bridge, "
                    "a separate process from the trading bot, and cannot reach "
                    "its breaker. Halt the bot itself from Telegram with /halt "
                    "or /emergency_stop."),
    })


# ── Static website serving ──────────────────────────────────────
# The legacy hackathon dashboards (warroom, dashboard-pro, live-signals, …)
# were retired: the product's one face is the app/ web platform. website/
# keeps only the gateway landing page, privacy, the archived hackathon
# submission, and media assets. Old page URLs redirect so bookmarks land on
# the gateway page instead of a 404.
# This must be LAST so API routes take priority over the static catchall.

_WEBSITE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "website")


# ── Chat ─────────────────────────────────────────────────────────

# The headless chat handler, built on first use around the engine this
# process owns — see bot/nlp/chat_facade.py for what it is and is not.
_chat_handler: Optional[Any] = None
_LANG_TAG_RE = re.compile(r"^[A-Za-z-]{2,12}$")


def _chat_facade():
    global _chat_handler
    if _chat_handler is None:
        from bot.nlp.chat_facade import headless_handler
        _chat_handler = headless_handler(engine)
    return _chat_handler


def _bridge_identity() -> str:
    """The user id the bridge's chat turn runs under — see `chat` below."""
    chat_id = str(CONFIG.telegram.chat_id or "").strip()
    if chat_id:
        return chat_id
    admins = [s.strip() for s in str(CONFIG.telegram.admin_ids or "").split(",") if s.strip()]
    return admins[0] if admins else "operator"


@app.post("/chat")
async def chat(req: ChatRequest,
               _token: str = Depends(require_dashboard_token),
               _rl: None = Depends(_require_rate_limit)):
    """Ask the chat brain a question, as the operator.

    The bearer token is the operator's — it is the same one that reaches
    /confirm and /risk/halt — so the turn runs with the operator's identity:
    their portfolio context in the system prompt, their tier routing, their
    keys. The model is offered NO tools on this surface (bot/nlp/chat_facade.py
    says why), and the reply is Telegram-flavoured HTML, exactly what the web
    gateway returns. `answered_by` is "none" when no model produced the text.

    This process is not the bot: its engine is a detached reader that runs no
    tick. The prompt says so for the bot's idea queue, its breaker and entry
    gate and its price feed, which were not read here, and names the book it
    describes as this process's copy (`telegram_handler._not_the_bot`).
    """
    if engine is None:
        raise HTTPException(status_code=503, detail="Engine not initialized")
    from bot.nlp.chat_facade import ask, check_question
    try:
        question = check_question(req.question)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    lang = req.lang.strip()
    if not _LANG_TAG_RE.match(lang):
        lang = ""
    # The operator's Telegram id keys their portfolio and their memory; a
    # bridge with no seeded operator still needs ONE stable identity so the
    # conversation has somewhere to live. It must also be an identity the
    # engine's VIEW policy recognises as the operator, or under per-user
    # live the prompt describes "no linked live account" for the account the
    # bot is trading on: the first admin id when TELEGRAM_CHAT_ID is unset,
    # and the literal "operator" only when neither is configured — which
    # `_is_operator_user` accepts in exactly that case and no other.
    user_id = _bridge_identity()
    try:
        return await ask(_chat_facade(), question, user_id=user_id,
                         is_admin=True, reply_lang=lang, surface="api")
    except Exception as exc:
        # Logged server-side, generic to the client: a provider error can
        # carry a credential-bearing URL (RC-AUD-013, same rule as /analyze).
        import logging
        logging.getLogger("api_bridge").error("Chat error: %s", exc)
        raise HTTPException(status_code=500, detail="Chat error (logged server-side)")


@app.get("/platform-url")
async def platform_url():
    """The app platform's base URL (operator-config WEBSITE_URL, empty if
    unset). The gateway landing page uses this to render its CTA."""
    return {"url": os.environ.get("WEBSITE_URL", "").rstrip("/")}


# ── Telemetry stream and ops reads ───────────────────────────────
#
# Everything here is behind the dashboard token (the WebSocket checks it
# itself: a dependency cannot gate a socket) and the per-IP limiter. The logic
# lives in bot/web/telemetry_stream.py and bot/web/ops_reads.py, where tests
# drive it without this app; these are the thin doors. They sit ABOVE the
# static mount below, which matches every path and must stay last.

_telemetry_hub = telemetry_stream.TelemetryHub()
_telemetry_feeds: Optional[telemetry_stream.TelemetryFeeds] = None


async def _orderbook_fetch(symbol: str) -> Any:
    """The order-flow signal for ``symbol``, or None when this process cannot
    read the venue (no engine, no exchange). Bounded by the same semaphore as
    every other exchange read here."""
    if engine is None:
        return None
    async with _EXCHANGE_SEMAPHORE:
        exchange = await engine.get_exchange()
        if exchange is None:
            return None
        return await engine.order_flow.analyze(exchange, symbol)


def _risk_log_path() -> str:
    """Where the bot writes its risk audit log (the logger's own directory)."""
    from bot.utils.logger import LOG_DIR
    return str(LOG_DIR / "risk.jsonl")


def _get_telemetry_feeds() -> telemetry_stream.TelemetryFeeds:
    global _telemetry_feeds
    if _telemetry_feeds is None:
        _telemetry_feeds = telemetry_stream.TelemetryFeeds(
            _telemetry_hub,
            lambda symbol: _orderbook_fetch(symbol),   # late-bound: one name to replace
            telemetry_stream.RiskLogTailer(_risk_log_path()),
        )
    return _telemetry_feeds


@app.websocket("/ws/telemetry")
async def telemetry_ws(ws: WebSocket):
    """Orderbook metrics and risk alerts, dollar-free, for a token holder.

    Close before accept (HTTP 403) when the address is over its limit. Auth,
    subscription, bounds and slow-client handling are `serve_session`."""
    if not _check_rate_limit(client_ip(ws)):
        await ws.close(code=telemetry_stream.CLOSE_TRY_LATER)
        return
    await telemetry_stream.serve_session(
        ws, hub=_telemetry_hub, feeds=_get_telemetry_feeds(),
        expected_token=_DASHBOARD_TOKEN,
        symbol_ok=lambda s: bool(_SYMBOL_RE.match(s)))


@app.get("/parity")
async def parity(_token: str = Depends(require_dashboard_token), _rl: None = Depends(_require_rate_limit)):
    """Live realized performance against the benchmark on record, as counts,
    ratios and verdict words. No dollar figure: `parity_payload` is a whitelist.

    A closed-trade record that exists and cannot be read is a 503 with
    `state: "unreadable"`, not a report over zero trades."""
    from bot.backtest.parity import DEFAULT_TRADES_FILE
    state, trades = await asyncio.to_thread(ops_reads.read_closed_trades, DEFAULT_TRADES_FILE)
    try:
        body = await asyncio.to_thread(
            ops_reads.parity_payload, state, trades, CONFIG.risk.commission_pct)
    except Exception as exc:
        return JSONResponse(status_code=503, content={
            "state": "unreadable", "error": type(exc).__name__})
    return JSONResponse(status_code=503 if state == "unreadable" else 200, content=body)


@app.get("/attestation")
async def attestation(_token: str = Depends(require_dashboard_token), _rl: None = Depends(_require_rate_limit)):
    """The audit-attestation public key and a re-derivation of the audit chain.
    Read-only: it signs nothing, creates no key, and appends nothing."""
    if engine is None:
        raise HTTPException(status_code=503, detail="Engine not initialized")
    try:
        body = await asyncio.to_thread(ops_reads.attestation_payload, engine.audit_chain)
    except Exception as exc:
        return JSONResponse(status_code=503, content={"error": type(exc).__name__})
    return body


@app.get("/redteam")
async def redteam(_token: str = Depends(require_dashboard_token), _rl: None = Depends(_require_rate_limit)):
    """The risk engine's red-team result: counts, rates and the names of any
    scenario that got through. A run that could not complete is a 503 with
    `ran: false`, which is not a pass."""
    body = await ops_reads.red_team_payload()
    return JSONResponse(status_code=200 if body.get("ran") else 503, content=body)


if os.path.isdir(_WEBSITE_DIR):
    # website/archive/hackathon/index.html is the frozen submission. The
    # StaticFiles mount below (html=True) redirects /archive/hackathon to
    # the slash path and serves that directory's index. nginx.conf names
    # the same file so the marketing host does not fall through to the
    # app shell, which has no such route and paints its own 404.

    @app.get("/warroom")
    @app.get("/warroom.html")
    @app.get("/live-signals")
    @app.get("/live-signals.html")
    @app.get("/register")
    @app.get("/register.html")
    @app.get("/dashboard")
    async def legacy_page_redirect():
        # Bookmarked legacy dashboards -> the platform when configured,
        # else the gateway landing page.
        target = os.environ.get("WEBSITE_URL", "").rstrip("/") or "/"
        return RedirectResponse(target, status_code=302)

    # Mount static assets (landing page, privacy, submission archive, media)
    app.mount("/", StaticFiles(directory=_WEBSITE_DIR, html=True), name="website")


# ── Run ──────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Before uvicorn reimports this module: the bridge is a server, and a
    # server does not start holding a mainnet signing key.
    from bot.web.mainnet_guard import refuse_server_start
    refuse_server_start()
    import uvicorn
    # Loopback by default: the web app reaches this bridge via localhost, and
    # it exposes trade-capable endpoints (/confirm, /close) — never bind it
    # to all interfaces unless the operator explicitly opts in.
    uvicorn.run(
        "api_bridge:app",
        host=os.getenv("API_BRIDGE_HOST", "127.0.0.1"),
        port=int(os.getenv("API_BRIDGE_PORT", "8000")),
        reload=False,
    )

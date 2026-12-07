"""
RUNECLAW — Live Web Dashboard API Server
=========================================
Thin aiohttp layer exposing engine state as JSON endpoints.
Runs alongside the Telegram bot on the same asyncio loop.

F-02 FIX: Bearer token authentication on all /api/* endpoints.
F-03 FIX: CORS restricted to configured origin (not wildcard).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import math
import os
import pathlib
import re
import time
from datetime import datetime, timezone
from typing import Any

from aiohttp import web

from bot.utils.build_info import short as build_short

# Lazy imports — engine may not be available during module load
_ENGINE = None

# F-02 FIX: Dashboard token from environment. If empty, API endpoints
# return 403 with a setup instruction (fail-closed).
_DASHBOARD_TOKEN: str = os.environ.get("DASHBOARD_TOKEN", "")

# F-03 FIX: Allowed CORS origin. Default to same-origin (empty = no CORS headers).
_CORS_ORIGIN: str = os.environ.get("DASHBOARD_CORS_ORIGIN", "")

# The operator secret, as an HttpOnly cookie. The pages used to keep it in
# localStorage under this same idea; the cookie name is different so a script
# cannot confuse the two, and the old key is deleted on load.
_DASHBOARD_COOKIE = "dashboard_auth"
_NOT_A_CREDENTIAL = frozenset({"null", "undefined", "false"})
_INLINE_SCRIPT = re.compile(
    r"<script(?![^>]*\ssrc\s*=)[^>]*>([\s\S]*?)</script>", re.IGNORECASE)


def _request_is_secure(request: web.Request) -> bool:
    """Secure only on HTTPS. A Secure cookie over plain HTTP is dropped, and
    this dashboard is bound to localhost in development."""
    scheme = getattr(request, "scheme", "") or ""
    if scheme == "https":
        return True
    headers = getattr(request, "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return False
    proto = headers.get("X-Forwarded-Proto", "")
    return str(proto).split(",")[0].strip() == "https"


def _presented_token(request: web.Request) -> str:
    """Bearer header first, then the HttpOnly cookie. Header-first keeps every
    existing API client (curl, the bridge) on the path it already uses."""
    headers = getattr(request, "headers", None)
    auth = ""
    if headers is not None and hasattr(headers, "get"):
        auth = headers.get("Authorization", "") or ""
    if isinstance(auth, str) and auth.startswith("Bearer "):
        raw = auth[7:].strip()
        if raw and raw not in _NOT_A_CREDENTIAL:
            return raw
    cookies = getattr(request, "cookies", None)
    if cookies is not None and hasattr(cookies, "get"):
        return str(cookies.get(_DASHBOARD_COOKIE) or "")
    return ""


def _script_hashes() -> list[str]:
    """SHA-256 of each inline script the two dashboard pages ship. Computed
    from the files FileResponse serves, so the policy cannot drift from them."""
    out: list[str] = []
    root = pathlib.Path(__file__).parent
    for name in ("dashboard.html", "performance_chart.html"):
        try:
            html = (root / name).read_text(encoding="utf-8")
        except OSError:
            continue
        for body in _INLINE_SCRIPT.findall(html):
            digest = base64.b64encode(
                hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
            token = f"'sha256-{digest}'"
            if token not in out:
                out.append(token)
    return out


def _content_security_policy() -> str:
    # connect-src is this origin only. The pages fetch /api/* here. Chart.js is
    # vendored, so script-src does not name a CDN. The two stylesheets @import
    # Google's font CSS, which then loads the font files from gstatic: those
    # two hosts, and no wildcard.
    scripts = " ".join(["'self'", *_script_hashes()])
    return "; ".join([
        "default-src 'self'",
        f"script-src {scripts}",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "img-src 'self' data:",
        "font-src 'self' https://fonts.gstatic.com",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ])


_CSP = _content_security_policy()


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_dict(obj: Any) -> dict:
    """Convert dataclass/model to dict safely."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in obj.__dict__.items() if not k.startswith("_")}
    return {}


# ── API Handlers ─────────────────────────────────────────────

async def handle_state(request: web.Request) -> web.Response:
    engine = request.app["engine"]
    data: dict[str, Any] = {"timestamp": _ts()}

    # Portfolio (combined from all users)
    try:
        if engine.user_portfolios.all_portfolios():
            snap = engine.user_portfolios.combined_snapshot()
        else:
            snap = engine.portfolio.snapshot()
        data["portfolio"] = _safe_dict(snap)
    except Exception:
        data["portfolio"] = {}

    # Risk
    try:
        data["risk"] = {
            "circuit_breaker_active": engine.risk.circuit_breaker_active,
            "consecutive_losses": engine.risk.consecutive_losses,
            **engine.risk.stats,
            "rejection_history": list(engine.risk.rejection_history[-10:]),
        }
    except Exception:
        data["risk"] = {}

    # Engine
    try:
        state_name = engine.state.value if hasattr(engine.state, "value") else str(engine.state)
        history = []
        for t in (engine.state_history or [])[-8:]:
            history.append({
                "from": t.from_state.value if hasattr(t.from_state, "value") else str(t.from_state),
                "to": t.to_state.value if hasattr(t.to_state, "value") else str(t.to_state),
                "reason": getattr(t, "reason", ""),
            })
        # RC-AUD-016: report the REAL trading mode, not a hardcoded True.
        # A hardcoded "simulation_mode": True made the dashboard show paper mode
        # even while trading live with real capital.
        #
        # RC-2026-023: `not is_live()` is a TWO-valued projection of a
        # four-valued world. A box with SIMULATION_MODE=false and
        # LIVE_TRADING_ENABLED=false -- the staging posture the runbook
        # describes -- places no orders and answered `simulation_mode: True`,
        # i.e. SIMULATION for a bot that is not simulating. An UNREADABLE
        # config answered the same thing, which is a confident verdict
        # manufactured from a failed read, in the reassuring direction.
        # mode_label() is this tree's canonical answer and already serves four
        # other surfaces: LIVE / PAPER / IDLE / UNKNOWN.
        try:
            from bot.config import CONFIG as _engine_cfg
            from bot.core.live_readiness import mode_label as _mode_label
            _trading_mode = _mode_label(_engine_cfg)
        except Exception:
            _trading_mode = "UNKNOWN"
        data["engine"] = {
            "state": state_name,
            "scan_interval": getattr(engine, "_scan_interval", 60),
            "pending_ideas": len(getattr(engine, "pending_ideas", [])),
            # Value-identical to the old `not is_live()` for every input,
            # including the failures: mode_label() answers LIVE exactly when
            # is_live() is True, and UNKNOWN on every read that raised -- where
            # the old code fell to its `except -> True` fail-safe. Kept so no
            # existing reader changes behaviour; new readers want trading_mode,
            # which can say "nobody read it".
            "simulation_mode": _trading_mode != "LIVE",
            "trading_mode": _trading_mode,
            "state_history": history,
        }
    except Exception:
        # Was {"state": "UNKNOWN"} with no mode key at all -- the client then
        # had nothing to distinguish "not read" from "paper".
        data["engine"] = {"state": "UNKNOWN", "trading_mode": "UNKNOWN"}

    # LLM Tiers — RESOLVED, not recited.
    #
    # This block used to serialise DEFAULT_TIER_ROUTING, a module constant,
    # into a payload named /api/state. It never called resolve_tier_config, so
    # the panel could not reflect an env pin, a runtime /settier override, the
    # admin premium table, or whether a key exists — it showed the same four
    # rows on every install, forever, and read as live engine state.
    #
    # THE AUDIENCE IS THE ENGINE, not the reader. This is an engine dashboard
    # beside an LLM cost figure, and the route that spends that money is the
    # one the autonomous analysis takes — engine.py reads
    # `engine_analysis_as_admin` for exactly that call. Hardcoding True would
    # be right only while that setting is left at its default, and wrong
    # silently the moment an operator turns it off.
    #
    # Shares `tier_report` with the Telegram card so the two cannot drift back
    # apart — they already had.
    try:
        from bot.core.proactive_monitor import latest_llm_probes
        from bot.formatters.llm_tier_card import apply_probe_readings
        from bot.llm.provider import BYOK, LLMConfig, LLMProvider, tier_report
        from bot.config import CONFIG as _CFG
        _env_cfg = LLMConfig(
            provider=(LLMProvider(_CFG.llm.provider) if _CFG.llm.provider
                      else LLMProvider.OPENAI),
            api_key=_CFG.llm.api_key, model=_CFG.llm.model,
            base_url=_CFG.llm.base_url,
        )
        _as_admin = bool(getattr(_CFG.analyzer, "engine_analysis_as_admin", True))
        data["llm_tiers"] = {r["tier"]: r for r in apply_probe_readings(
            tier_report(BYOK.get_active_config(_env_cfg), is_admin=_as_admin),
            latest_llm_probes())}
    except Exception:
        # NOT {}. An empty mapping is a readable answer meaning "no tiers", and
        # the panel rendered it as one — or, worse, skipped the update and left
        # the previous poll's routing on screen, which reads as current.
        data["llm_tiers"] = None

    # Chat figure check, per model. None means this process has not measured
    # one — the panel says "not measured", which is not a 0% unverified rate.
    try:
        from bot.nlp.grounding import public_line, snapshot
        data["chat_grounding"] = public_line(snapshot())
    except Exception:
        data["chat_grounding"] = None

    # Cost
    try:
        cost_snap = engine.cost.snapshot()
        data["cost"] = _safe_dict(cost_snap)
    except Exception:
        # NOT {}. `{}` is truthy, so the panel painted `0` calls and `$0.0000`
        # — a measured claim that the brain has cost nothing, manufactured from
        # a failed read.
        data["cost"] = None

    return web.json_response(data)


async def handle_positions(request: web.Request) -> web.Response:
    engine = request.app["engine"]
    positions = []
    try:
        # Gather positions from all user portfolios
        for uid, port in engine.user_portfolios.all_portfolios().items():
            trailing = port.get_trailing_status() if hasattr(port, 'get_trailing_status') else {}
            for pos in port.open_positions:
                d = _safe_dict(pos)
                d["user_id"] = uid
                tid = getattr(pos, "trade_id", "")
                if tid in trailing:
                    d.update(trailing[tid])
                positions.append(d)
    except Exception:
        pass
    return web.json_response({"positions": positions})


async def handle_signals(request: web.Request) -> web.Response:
    engine = request.app["engine"]
    # The published calls per pair, from the outcome ledger /signals reads. It
    # read `engine.signal_tracker`, which the engine does not have, so this
    # answered an empty list forever. `signals_read` is False for a ledger that
    # could not be read, which an empty list on its own could not say.
    from bot.core.signal_outcomes import ledger_summary
    signals = []
    summary = None
    try:
        summary = await asyncio.to_thread(ledger_summary)
    except Exception as exc:  # noqa: BLE001 -- reported as unread below
        logging.getLogger(__name__).warning(
            "signal ledger summary failed: %s", type(exc).__name__)
    for symbol, stats in ((summary or {}).get("pairs") or {}).items():
        signals.append({"symbol": symbol, **stats})

    # Also include recent trade history
    trades = []
    try:
        for uid, port in engine.user_portfolios.all_portfolios().items():
            for t in (port.trade_history or [])[-20:]:
                trades.append(_safe_dict(t))
    except Exception:
        pass

    return web.json_response({"signals": signals, "signals_read": summary is not None,
                              "trades": trades})


# ── Analytics (equity curve / performance) ───────────────────
# The engine keeps no persistent equity time-series (MetricsEngine is built on
# demand), so the curve is RECONSTRUCTED from realized closed-trade PnL: start
# at the summed initial balance and step by each trade's net PnL in close-time
# order. Read-only and aggregate (operator-level), matching the existing /api/*
# surface — so it is gated by the same fail-closed Bearer auth.

def _portfolios_for_analytics(engine) -> list:
    """Operator-level view: every user portfolio, or the base one if none exist.

    Mirrors handle_state/handle_signals, which aggregate across
    engine.user_portfolios and fall back to engine.portfolio.
    """
    try:
        ups = engine.user_portfolios.all_portfolios()
    except Exception:
        ups = None
    if ups:
        return list(ups.values())
    return [engine.portfolio]


def _reconstruct_equity_curve(portfolios: list) -> tuple[float, list[tuple[datetime, float]], list]:
    """Aggregate realized-equity series across portfolios.

    Returns ``(initial_balance, points, closed_trades)`` where ``points`` is a
    list of ``(timestamp, equity)`` in close-time order (seeded with the opening
    balance) and ``closed_trades`` is the merged closed-trade set for metrics.
    """
    initial = 0.0
    closed: list = []
    for p in portfolios:
        initial += float(getattr(p, "_initial_balance", 0.0) or 0.0)
        try:
            history = p.trade_history
        except Exception:
            history = []
        for t in history:
            if getattr(t, "closed_at", None) is not None:
                closed.append(t)
    closed.sort(key=lambda t: t.closed_at)

    points: list[tuple[datetime, float]] = []
    equity = initial
    if closed:
        seed_ts = closed[0].opened_at or closed[0].closed_at
        points.append((seed_ts, initial))
    for t in closed:
        equity += t.pnl
        points.append((t.closed_at, equity))
    return initial, points, closed


async def handle_performance(request: web.Request) -> web.Response:
    """Aggregate performance metrics + breakdown (read-only)."""
    engine = request.app["engine"]
    try:
        from bot.core.metrics import MetricsEngine
        portfolios = _portfolios_for_analytics(engine)
        initial, points, closed = _reconstruct_equity_curve(portfolios)
        me = MetricsEngine()
        # Feed the reconstructed curve so drawdown / Calmar / equity_high are
        # populated (compute() reads MetricsEngine._equity_curve internally).
        for ts, eq in points:
            me.record_equity(eq, ts)
        snap = me.compute(closed)
        breakdown = me.compute_breakdown(closed)
        current_equity = points[-1][1] if points else initial
        return web.json_response({
            "timestamp": _ts(),
            "initial_balance": round(initial, 2),
            "current_equity": round(current_equity, 2),
            "metrics": _safe_dict(snap),
            "breakdown": breakdown,
        })
    except Exception as exc:
        return web.json_response({"error": str(exc)[:200]}, status=500)


async def handle_equitycurve(request: web.Request) -> web.Response:
    """Reconstructed equity curve with running drawdown (read-only)."""
    engine = request.app["engine"]
    try:
        portfolios = _portfolios_for_analytics(engine)
        initial, points, _ = _reconstruct_equity_curve(portfolios)
        series = []
        peak = initial
        for ts, eq in points:
            peak = max(peak, eq)
            dd = ((peak - eq) / peak * 100.0) if peak > 0 else 0.0
            series.append({
                "timestamp": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                "equity": round(eq, 2),
                "drawdown_pct": round(dd, 4),
            })
        return web.json_response({
            "timestamp": _ts(),
            "initial_balance": round(initial, 2),
            "count": len(series),
            "points": series,
        })
    except Exception as exc:
        return web.json_response({"error": str(exc)[:200]}, status=500)


async def handle_session(request: web.Request) -> web.Response:
    """Trade the operator's token for an HttpOnly cookie.

    Registered at POST /api/session. auth_middleware lets that one POST
    through, because the cookie this handler sets is what every later call
    presents: the check below is the gate, the same compare_digest the
    middleware uses for a bearer. Every later `/api/*` call is a GET, and
    SameSite=Lax already withholds the cookie from a cross-site POST, so
    there is no second CSRF token. This process has no cookie-authenticated
    state change. The login POST itself is useless without the secret in
    its body.
    """
    if not _DASHBOARD_TOKEN:
        return web.json_response(
            {"error": "DASHBOARD_TOKEN not configured. Set it in .env to enable the API."},
            status=403,
        )
    try:
        body = await request.json()
    except Exception:
        body = None
    token = ""
    if isinstance(body, dict):
        token = str(body.get("token") or "").strip()
    if not token or token in _NOT_A_CREDENTIAL or not hmac.compare_digest(token, _DASHBOARD_TOKEN):
        return web.json_response({"error": "unauthorized"}, status=401)
    resp = web.json_response({"ok": True})
    resp.set_cookie(
        _DASHBOARD_COOKIE, token,
        max_age=30 * 24 * 60 * 60,
        httponly=True,
        samesite="Lax",
        secure=_request_is_secure(request),
        path="/",
    )
    return resp


async def handle_chart_js(request: web.Request) -> web.StreamResponse:
    """Chart.js 4.4.1, vendored. The page used to load it from jsDelivr with
    no integrity attribute. Served under /api/ so auth_middleware gates it;
    the chart page inserts the tag only after the session cookie exists."""
    path = pathlib.Path(__file__).parent / "vendor" / "chart.umd.min.js"
    if path.is_file():
        return web.FileResponse(path)
    return web.Response(text="Chart library not found", status=404)


async def handle_index(request: web.Request) -> web.Response:
    """Serve the dashboard HTML."""
    html_path = pathlib.Path(__file__).parent / "dashboard.html"
    if html_path.exists():
        # No content_type kwarg: aiohttp's FileResponse does not accept one
        # (it takes `headers=` instead) and raised TypeError on every hit —
        # a 500 on the gateway's index route. FileResponse infers text/html
        # from the .html suffix, as handle_performance_chart below relies on.
        return web.FileResponse(html_path)
    return web.Response(text="Dashboard HTML not found", status=404)


async def handle_performance_chart(request: web.Request) -> web.Response:
    """Serve the performance charting page.

    Like the dashboard index, the PAGE itself is unauthenticated (it carries no
    data) — it fetches /api/performance and /api/equitycurve client-side with
    the HttpOnly session cookie, and those endpoints stay gated by
    auth_middleware. A Bearer header still works for a non-browser client.
    """
    html_path = pathlib.Path(__file__).parent / "performance_chart.html"
    if html_path.exists():
        # FileResponse infers text/html from the .html suffix.
        return web.FileResponse(html_path)
    return web.Response(text="Performance chart HTML not found", status=404)


# ── Operational endpoints (liveness / readiness / metrics) ───────────
# Unauthenticated by design: auth_middleware only guards /api/*, and these are
# standard probe/scrape endpoints. /metrics exposes ONLY non-financial
# operational counters (uptime, connectivity, latency, counts) — never equity,
# PnL or any per-user data — so it is safe to expose to a scraper.

def _is_ready(snap) -> bool:
    """Readiness = nothing has REPORTED a failure.

    RC-2026-014, and the choice here is deliberate. This used to read
    `bool(exchange_connected) and status != "CRITICAL"` with a docstring
    promising it "fails CLOSED if health can't be determined". That promise was
    never tested, because `exchange_connected` defaulted to True and `status`
    to HEALTHY -- so the endpoint answered 200 off values nobody had written,
    which is the opposite of failing closed.

    When that was written the monitor had no feeder anywhere in the tree, so
    "not determined" was its PERMANENT state and the literal fail-closed
    reading would have returned 503 forever -- an outage that is not happening.
    That is no longer true: `RuneClawEngine._record_exchange_read` reports every
    read through `_cached_ohlcv`, so UNKNOWN now means one specific, temporary
    thing -- this process has not completed its first exchange read yet.

    The predicate is unchanged anyway, and on purpose. A REPORTED failure fails
    readiness; an ABSENT reading does not. UNKNOWN is the boot window, and the
    body says `health_observed: false` throughout it, so the difference stays
    legible to anything that reads more than the status code. Failing closed on
    the boot window is a defensible orchestrator contract and NOT what this
    endpoint promises today; changing it would change how a load balancer
    treats a restarting instance, which is a deployment decision, not a
    honesty fix.

    What the feeders bought is that the two branches below can now actually
    fire. Until this commit they were unreachable -- `status` never left
    UNKNOWN and `exchange_connected` was never written -- so this function had
    exactly one possible answer and the 503 path was decoration.
    """
    if getattr(snap, "status", None) == "CRITICAL":
        return False
    # `is False` -- an explicit report of disconnection. None is "nobody
    # looked", and bool(None) would have silently meant "down".
    return getattr(snap, "exchange_connected", None) is not False


async def handle_health(request: web.Request) -> web.Response:
    """Liveness: the web server is up and serving. Always 200 (it answered).

    `build` names WHICH COMMIT answered — the machine-readable twin of the web
    app's /api/version, which has carried the same field since July for the
    same stated reason: "lets anyone confirm a deploy actually landed instead
    of guessing." On 2026-08-20 the bot could not be asked that at all; a
    deploy had reset to a mirror 255 commits stale and every other check
    agreed it was fine.

    Public metadata only — a short commit id, already published by /api/version
    from this same repository, so nothing new is disclosed. Resolved once and
    memoised, and every failure path inside it yields "unknown" rather than
    raising, so liveness cannot be made to fail by asking.
    """
    # `gateway` is the one thing this endpoint knows that the caller cannot
    # infer from a 200: the dashboard answering says nothing about whether
    # /gateway/* mounted, and that is exactly the question a failed probe of
    # /gateway/health leaves open. Defaults to "unknown" rather than a
    # cheerful value — an older app object that never set it has not told us
    # the gateway is fine.
    # The scan heartbeat. Missing is unknown, never a recent scan: an engine
    # that has not stamped one has not told us it is scanning. A stamp inside
    # the window is a batch that is still checking in. Older than the window
    # is a scan that has stopped.
    scan = "unknown"
    try:
        eng = request.app.get("engine")
        from bot.core.scan_lane import SCAN_HEARTBEAT_FRESH_S, scan_heartbeat_state
        stamp = getattr(eng, "_scan_heartbeat_mono", None) if eng is not None else None
        scan = scan_heartbeat_state(stamp, time.monotonic(), SCAN_HEARTBEAT_FRESH_S)
    except Exception:
        scan = "unknown"
    return web.json_response({
        "status": "ok",
        "build": build_short(),
        "gateway": request.app.get("gateway_status", "unknown"),
        "scan": scan,
        "timestamp": _ts(),
    })


async def handle_ready(request: web.Request) -> web.Response:
    """Readiness: 503 once something REPORTS a fault, 200 otherwise.

    This said "fails CLOSED — if health can't be determined the bot is
    reported NOT ready". It never did that. `_is_ready` chose the opposite
    reading deliberately and documents why at length; this docstring was simply
    left behind, promising a contract the handler underneath it does not
    implement — which is worse than the old behaviour, because an operator
    configuring a probe reads the promise and not the predicate.

    The honest statement of the contract: a reported CRITICAL or a reported
    exchange disconnection returns 503. An unreported reading — the window
    before this process has completed its first exchange read — returns 200
    with `health_observed: false` in the body, which is the field to alert on
    if you want the strict reading.
    """
    engine = request.app["engine"]
    try:
        snap = engine.health.snapshot()
        ready = _is_ready(snap)
        body = {
            "ready": ready,
            "status": getattr(snap, "status", "UNKNOWN"),
            # Was `bool(...)`, which rendered "nobody checked" as False, i.e.
            # as a reported disconnection. null says which it is.
            "exchange_connected": getattr(snap, "exchange_connected", None),
            # The honest qualifier on `ready` above: false means this instance
            # answered 200 because nothing reported a fault, NOT because
            # anything confirmed it healthy.
            "health_observed": getattr(snap, "status", "UNKNOWN") != "UNKNOWN",
            "uptime_seconds": getattr(snap, "uptime_seconds", 0.0),
        }
        return web.json_response(body, status=200 if ready else 503)
    except Exception as exc:
        return web.json_response(
            {"ready": False, "error": type(exc).__name__}, status=503)


#: The most gate labels one scrape will carry. The names come from the risk
#: engine's own check strings, so the set is bounded by the code; the cap keeps
#: a future check that interpolates a symbol into its name from becoming an
#: unbounded label set, which is how a Prometheus server gets taken down.
_MAX_GATE_LABELS = 64


def _label_value(value: object) -> str:
    """A Prometheus label value: backslash, quote and newline escaped, as the
    text exposition format requires."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _llm_endpoint_series() -> list[tuple[str, str, str, list[tuple[dict, int]]]]:
    """``[(name, help, type, [(labels, value)])]`` from the LLM endpoint
    breakers (`bot/llm/endpoint_health.py`), summed per provider.

    Only providers asked since start appear: one never asked has measured
    nothing, and a row of zeros would say it had. No label carries a model,
    a host or a key, and no value is error text. An outcome is `ok`, the
    cause a failure read as, or `not_judged` (a call cut short by its
    caller, or an error of this codebase's own making).
    """
    from bot.llm.endpoint_health import LLM_HEALTH
    totals = LLM_HEALTH.provider_totals()
    if not totals:
        return []
    calls: list[tuple[dict, int]] = []
    skipped: list[tuple[dict, int]] = []
    pauses: list[tuple[dict, int]] = []
    paused: list[tuple[dict, int]] = []
    for provider in sorted(totals):
        row = totals[provider]
        for outcome in sorted(row["outcomes"]):
            calls.append(({"provider": provider, "outcome": outcome},
                          row["outcomes"][outcome]))
        if row["not_judged"]:
            calls.append(({"provider": provider, "outcome": "not_judged"},
                          row["not_judged"]))
        skipped.append(({"provider": provider}, row["skipped"]))
        pauses.append(({"provider": provider}, row["pauses"]))
        paused.append(({"provider": provider}, row["paused"]))
    return [
        ("runeclaw_llm_calls_total",
         "LLM calls by provider and outcome: ok, the cause a failure read as, "
         "or not_judged.", "counter", calls),
        ("runeclaw_llm_calls_skipped_total",
         "LLM calls skipped without a request because the endpoint was paused.",
         "counter", skipped),
        ("runeclaw_llm_pauses_total",
         "Times an LLM endpoint was paused after failing.", "counter", pauses),
        ("runeclaw_llm_endpoints_paused",
         "LLM endpoints paused right now.", "gauge", paused),
    ]


def _measured(value: object) -> "float | None":
    """``value`` as a finite float, or None. A bool is not a measurement and
    neither is NaN/inf: the exposition has no spelling for "unread", so an
    unreadable figure is OMITTED by the caller, never written as 0."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _scan_series(engine) -> "list[tuple[str, float, str, str]]":
    """(name, value, help, type) for the scan phase, from what the engine
    measured and nothing it did not.

    The source is ``RuneClawEngine._phase_durations["scan"]`` (the tick's own
    per-phase timer) and the scan heartbeat stamp. No histogram is built over
    them: the engine keeps the last and the peak, not the samples, and bucket
    counts derived from two numbers would be a distribution nobody observed.

    A scan that TIMED OUT recorded its cap as its duration, which is a floor and
    not a reading (`_record_phase_duration`), so the last-run gauge is omitted
    for it and `runeclaw_scan_last_timed_out` says why. The peak is a floor when
    `runeclaw_scan_timed_out` is 1, and its help text says so.
    """
    out: list[tuple[str, float, str, str]] = []
    rec = (getattr(engine, "_phase_durations", None) or {}).get("scan")
    if isinstance(rec, dict):
        last_timed_out = bool(rec.get("last_timed_out"))
        last = _measured(rec.get("last_s"))
        peak = _measured(rec.get("peak_s"))
        cap = _measured(rec.get("cap_s"))
        if last is not None and not last_timed_out:
            out.append(("runeclaw_scan_latency_last_seconds", last,
                        "Duration of the last completed scan phase (seconds).", "gauge"))
        if peak is not None:
            out.append(("runeclaw_scan_latency_peak_seconds", peak,
                        "Slowest scan phase since boot (seconds); a lower bound "
                        "while runeclaw_scan_timed_out is 1.", "gauge"))
        if cap is not None and cap > 0:
            out.append(("runeclaw_scan_latency_cap_seconds", cap,
                        "The scan phase's timeout (seconds).", "gauge"))
        out.append(("runeclaw_scan_last_timed_out", float(int(last_timed_out)),
                    "1 if the last scan phase was cut off by its timeout.", "gauge"))
        out.append(("runeclaw_scan_timed_out", float(int(bool(rec.get("timed_out")))),
                    "1 if any scan phase has timed out since boot (sticky).", "gauge"))
    stamp = _measured(getattr(engine, "_scan_heartbeat_mono", None))
    if stamp is not None:
        age = max(0.0, time.monotonic() - stamp)
        out.append(("runeclaw_scan_heartbeat_age_seconds", age,
                    "Seconds since a scan batch last checked in.", "gauge"))
    return out


def _gate_rejection_rows(engine) -> "list[tuple[str, int]]":
    """(gate, failures) from the risk engine's per-gate counters, sorted.

    A rejection that fails several gates counts under each of them, so the sum
    over gates can exceed `runeclaw_risk_rejections_total`; the help text says
    so. A gate that has been evaluated and never failed is a MEASURED zero and
    is emitted as one. No risk engine, or no counters, is no rows."""
    stats = engine.risk.gate_stats()
    if not isinstance(stats, dict):
        return []
    rows: list[tuple[str, int]] = []
    for gate, rec in stats.items():
        failed = rec.get("failed") if isinstance(rec, dict) else None
        n = _measured(failed)
        if n is None or not str(gate).strip():
            continue
        rows.append((str(gate), int(n)))
    rows.sort()
    return rows[:_MAX_GATE_LABELS]


def _signal_outcome_series(engine) -> "list[tuple[str, float, str, str]]":
    """The published-signal outcome walk, from what its last pass recorded
    (`RuneClawEngine._note_signal_outcome_pass`). Counts only.

    Nothing before a first pass: an engine that has not walked has no backlog
    reading, and a gauge at 0 would say the backlog is empty. A figure the last
    pass could not read (its ledger write did not land) is left out alone."""
    stats = getattr(engine, "_signal_outcome_stats", None)
    if not isinstance(stats, dict) or not isinstance(stats.get("last"), dict):
        return []
    out: list[tuple[str, float, str, str]] = []
    for key, help_text, mtype in (
            ("passes_total", "Signal outcome passes run since boot.", "counter"),
            ("landed_total", "Signal outcome re-sends that reached the website since boot.",
             "counter"),
            ("fetch_errors_total", "Candle reads the outcome walk could not make since boot.",
             "counter")):
        value = _measured(stats.get(key))
        if value is not None:
            out.append((f"runeclaw_signal_outcome_{key}", value, help_text, mtype))
    last = stats["last"]
    for key, help_text in (
            ("pending", "Published calls still pending in the outcome ledger after the last pass."),
            ("ledger_rows", "Rows in the outcome ledger after the last pass."),
            ("due", "Pending calls that were due for a walk on the last pass."),
            ("deferred", "Due calls the last pass left for a later one (market bound or backoff)."),
            ("fetch_errors", "Candle reads the last pass could not make.")):
        value = _measured(last.get(key))
        if value is not None:
            out.append((f"runeclaw_signal_outcome_{key}", value, help_text, "gauge"))
    stamp = _measured(stats.get("last_pass_unix"))
    if stamp is not None:
        out.append(("runeclaw_signal_outcome_last_pass_age_seconds",
                    max(0.0, time.time() - stamp),
                    "Seconds since the outcome walk last ran a pass.", "gauge"))
    return out


def _swarm_series(engine) -> "list[tuple[str, float, str, str]]":
    """The swarm's worker count and halt latch, or nothing when no swarm is
    attached: SWARM_ENABLED is off by default, and an engine with no swarm has
    zero workers only in the sense that it has no swarm to count."""
    swarm = getattr(engine, "_swarm", None)
    if swarm is None:
        return []
    status = swarm.status()
    workers = status.get("workers")
    if not isinstance(workers, dict):
        return []
    out: list[tuple[str, float, str, str]] = [
        ("runeclaw_swarm_workers_active",
         float(sum(1 for running in workers.values() if running is True)),
         "Swarm worker tasks currently running.", "gauge"),
        ("runeclaw_swarm_workers_total", float(len(workers)),
         "Swarm worker tasks the coordinator owns.", "gauge"),
    ]
    halted = status.get("halted")
    if isinstance(halted, bool):
        out.append(("runeclaw_swarm_halted", float(int(halted)),
                    "1 if the swarm's halt latch is set.", "gauge"))
    return out


def _render_prometheus(engine) -> str:
    """Hand-rolled Prometheus text exposition (no prometheus_client dependency).

    Only non-financial operational signals — safe for an unauthenticated scrape.
    """
    lines: list[str] = []

    def metric(name: str, value, help_text: str, mtype: str = "gauge") -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {mtype}")
        lines.append(f"{name} {value}")

    metric("runeclaw_up", 1, "1 if the bot web server is serving.")
    try:
        s = engine.health.snapshot()
        metric("runeclaw_ready", int(_is_ready(s)), "1 if the bot is ready to trade.")
        metric("runeclaw_uptime_seconds", s.uptime_seconds, "Process uptime in seconds.", "counter")
        # RC-2026-014: OMIT, not zero. Prometheus has no value meaning "no
        # reading", so a gauge emitted at 0 for an unfed monitor gives every
        # alert on it a permanently-satisfied condition -- and emitting the
        # None directly is not valid exposition at all, which would make a
        # scraper reject this whole payload and take the real metrics with it.
        # An absent series is how "not measured" is spelled here.
        metric("runeclaw_health_observed", int(s.status != "UNKNOWN"),
               "1 if anything has reported health; 0 means the gauges below are absent.")
        if s.exchange_connected is not None:
            metric("runeclaw_exchange_connected", int(bool(s.exchange_connected)),
                   "1 if the exchange is connected.")
        metric("runeclaw_ws_connected", int(bool(s.ws_connected)), "1 if the market-data websocket is connected.")
        if s.api_latency_ms is not None:
            metric("runeclaw_api_latency_ms", s.api_latency_ms, "Rolling average API latency (ms).")
        if s.api_latency_p99_ms is not None:
            metric("runeclaw_api_latency_p99_ms", s.api_latency_p99_ms, "p99 API latency (ms).")
        if s.error_rate_pct is not None:
            metric("runeclaw_api_error_rate_pct", s.error_rate_pct, "API error rate over the window (percent).")
        metric("runeclaw_api_calls_total", s.total_api_calls, "Total API calls observed.", "counter")
        metric("runeclaw_api_errors_total", s.total_errors, "Total API errors observed.", "counter")
    except Exception:
        pass
    try:
        metric("runeclaw_open_positions", len(list(engine.portfolio.open_positions)),
               "Number of currently open positions.")
    except Exception:
        pass
    try:
        metric("runeclaw_circuit_breaker_active", int(bool(engine.risk.circuit_breaker_active)),
               "1 if the risk circuit breaker is tripped.")
        metric("runeclaw_consecutive_losses", engine.risk.consecutive_losses,
               "Consecutive losing trades.")
        rstats = engine.risk.stats
        if isinstance(rstats, dict):
            if "total_checks" in rstats:
                metric("runeclaw_risk_checks_total", rstats["total_checks"],
                       "Total risk evaluations.", "counter")
            if "total_rejections" in rstats:
                metric("runeclaw_risk_rejections_total", rstats["total_rejections"],
                       "Total risk rejections.", "counter")
    except Exception:
        pass
    # Each block below is its own try: one dead source leaves its own series
    # out and says nothing false about the others (the "omit" strategy).
    try:
        for name, value, help_text, mtype in _scan_series(engine):
            metric(name, repr(round(value, 6)), help_text, mtype)
    except Exception:
        pass
    try:
        gate_rows = _gate_rejection_rows(engine)
        if gate_rows:
            lines.append("# HELP runeclaw_risk_gate_rejections_total Risk-gate failures by gate "
                         "(a rejection that fails several gates counts under each).")
            lines.append("# TYPE runeclaw_risk_gate_rejections_total counter")
            for gate, failed in gate_rows:
                lines.append(f'runeclaw_risk_gate_rejections_total{{gate="{_label_value(gate)}"}} {failed}')
    except Exception:
        pass
    try:
        for name, value, help_text, mtype in _swarm_series(engine):
            metric(name, repr(round(value, 6)), help_text, mtype)
    except Exception:
        pass
    try:
        for name, value, help_text, mtype in _signal_outcome_series(engine):
            metric(name, repr(round(value, 6)), help_text, mtype)
    except Exception:
        pass
    try:
        for name, help_text, mtype, samples in _llm_endpoint_series():
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {mtype}")
            for labels, value in samples:
                rendered = ",".join(f'{k}="{_label_value(v)}"'
                                    for k, v in labels.items())
                lines.append(f"{name}{{{rendered}}} {value}")
    except Exception:
        pass

    return "\n".join(lines) + "\n"


async def handle_metrics(request: web.Request) -> web.Response:
    """Prometheus exposition of operational metrics (text/plain)."""
    engine = request.app["engine"]
    return web.Response(text=_render_prometheus(engine), content_type="text/plain")


# ── Auth Middleware (F-02 FIX) ────────────────────────────────

@web.middleware
async def auth_middleware(request: web.Request, handler):
    """Require Bearer token on /api/* endpoints.

    F-02 FIX: All API endpoints now require DASHBOARD_TOKEN to be set
    and provided via Authorization header.  The index page (/) is
    served without auth so the dashboard HTML can load.

    RC-AUD-017: the /api/* handlers return AGGREGATE multi-user state —
    every user's positions, equity, rejection history, LLM routing, and
    cost (see handle_state/handle_positions/handle_signals). There is no
    per-request auth-identity plumbing to scope responses to a single
    operator, so this surface MUST stay (a) token-gated and (b) bound to a
    trusted network. The "no DASHBOARD_TOKEN configured" branch below is
    therefore fail-closed (returns 403, never serves data), and bot/main.py
    binds the dashboard to a configurable host (DASHBOARD_BIND_HOST) that
    should be localhost or a private/docker network, never the public
    internet. Do NOT relax either control without adding real per-user
    request scoping first.
    """
    if request.path.startswith("/api/"):
        if not _DASHBOARD_TOKEN:
            # Fail-closed: with no token there is no way to authenticate the
            # caller, so refuse rather than expose aggregate multi-user state.
            return web.json_response(
                {"error": "DASHBOARD_TOKEN not configured. Set it in .env to enable the API."},
                status=403,
            )
        # POST /api/session is how the cookie comes to exist. The middleware's
        # header-or-cookie read cannot see a secret that has not been stored,
        # and the handler checks the body with the same compare_digest. The
        # exception is this method and this path: a GET of it, and every other
        # /api/ path including the vendored chart, stays on the check below.
        if request.method == "POST" and request.path == "/api/session":
            return await handler(request)
        token = _presented_token(request)
        if not token or not hmac.compare_digest(token, _DASHBOARD_TOKEN):
            return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


# ── CORS Middleware (F-03 FIX) ────────────────────────────────

@web.middleware
async def security_middleware(request: web.Request, handler):
    """CSP and the companion headers, on every response including a 401.

    script-src is `'self'` plus the hash of each inline block the HTML files
    actually contain. connect-src is `'self'`: the browser talks to this
    process, not to a CDN and not to the bot gateway as its own origin.
    """
    resp = await handler(request)
    resp.headers["Content-Security-Policy"] = _CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp


@web.middleware
async def cors_middleware(request: web.Request, handler):
    """Restricted CORS — only the configured origin is allowed.

    F-03 FIX: Replaced wildcard `*` with explicit origin from
    DASHBOARD_CORS_ORIGIN env var.  If not set, no CORS headers
    are emitted (same-origin only).
    """
    if request.method == "OPTIONS":
        resp = web.Response()
    else:
        resp = await handler(request)
    if _CORS_ORIGIN:
        resp.headers["Access-Control-Allow-Origin"] = _CORS_ORIGIN
        resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return resp


# ── App Factory ──────────────────────────────────────────────

def create_app(engine, tg_handler=None) -> web.Application:
    """Create the dashboard web application.

    Args:
        engine: RuneClawEngine instance (or any object with
                portfolio, risk, cost, state attributes).
        tg_handler: optional TelegramHandler; when provided, the web user
                gateway (/gateway/* — website chat + manual trades) is
                mounted as a sub-app with its own fail-closed
                WEB_GATEWAY_SECRET auth (the Bearer auth_middleware here
                only guards /api/*, so the sub-app's own middleware is the
                sole gate on /gateway/*).
    """
    app = web.Application(middlewares=[security_middleware, cors_middleware, auth_middleware])
    app["engine"] = engine
    app.router.add_get("/", handle_index)
    app.router.add_get("/chart", handle_performance_chart)
    app.router.add_post("/api/session", handle_session)
    app.router.add_get("/api/vendor/chart.umd.min.js", handle_chart_js)
    app.router.add_get("/api/state", handle_state)
    app.router.add_get("/api/positions", handle_positions)
    app.router.add_get("/api/signals", handle_signals)
    app.router.add_get("/api/performance", handle_performance)
    app.router.add_get("/api/equitycurve", handle_equitycurve)
    # Operational probes / scrape (unauthenticated; non-sensitive).
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ready", handle_ready)
    app.router.add_get("/metrics", handle_metrics)
    # ── the gateway, and WHETHER IT MOUNTED ────────────────────────────────
    #
    # Two things probe `/gateway/health`: the launcher, which gates DEPLOY_DONE
    # on it, and proactive_monitor._probe_public_gateway, whose stated job is
    # telling a dead tunnel apart from a firewall. Both were asking a route
    # that can silently not exist — `tg_handler` absent, or `build_gateway`
    # raising into a `logging.warning` on a logger nobody reads — while the
    # dashboard's own /health went on answering 200.
    #
    # So :8080 looks up, /gateway/health 404s, and the operator is told the
    # TUNNEL is broken. That is a third fault being reported as one of the two
    # the probe exists to distinguish, and it sends someone to restart
    # cloudflared over a route the bot never registered. Reported live on
    # 2026-09-02 as "bot health endpoint not responding".
    #
    # THREE values, because "nobody asked for it" and "it was asked for and
    # broke" are different facts with different remedies, and neither is the
    # good one. Stored on the app so the endpoint that DOES answer can say why
    # the other does not.
    app["gateway_status"] = "not_requested"
    if tg_handler is not None:
        try:
            from bot.web.user_gateway import build_gateway
            app.add_subapp("/gateway", build_gateway(engine, tg_handler))
            app["gateway_status"] = "mounted"
        except Exception as exc:  # never let the gateway break the dashboard
            app["gateway_status"] = "failed"
            # audit, not logging.warning: this is the line that explains a
            # DEPLOY_DONE that should not have been. The class name only —
            # a gateway build failure can carry configuration in its message.
            try:
                from bot.utils.logger import audit, system_log
                audit(system_log,
                      f"Web gateway did not mount ({type(exc).__name__}) — "
                      f"/gateway/* will 404 while the dashboard answers 200",
                      action="gateway_mount", result="FAILED")
            except Exception:
                import logging
                logging.getLogger(__name__).error(
                    "Web gateway not mounted: %s", type(exc).__name__)
    return app

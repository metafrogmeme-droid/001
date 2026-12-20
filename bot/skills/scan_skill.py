"""RUNECLAW Deep Scan Skill — Telegram /scan command module."""
from __future__ import annotations
import asyncio
import logging
import time
from datetime import datetime
from collections import Counter
from typing import NamedTuple, Optional
import numpy as np
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from bot.compat import UTC
from bot.core.chart_patterns import scan_all_chart_patterns
from bot.core.signal_confidence import pattern_score_text
from bot.core.signal_sources import CONFLUENCE_LABEL
from bot.core.v21.feed import held_snapshot
from bot.utils.models import Direction, MarketSignal, RiskVerdict, TradeIdea
from bot.utils.candles import drop_forming_candle, ohlc_on_record
from bot.core.position_telemetry import price_on_record
from bot.core.scan_levels import ScanLevels, scan_levels, stop_words, target_words
from bot.core.trade_costs import net_reward_risk, rr_fields
from bot.formatters.rich_cards import (
    fetch_analysis_data,
    render_analysis_card,
    compute_rsi as _compute_rsi,
    compute_atr as _compute_atr,
)
from bot.utils.site_url import site_url
from bot.skills.scan_coverage import (
    coverage_note,
    no_direction_note,
    empty_result_line,
    unreadable_verdict,
)

log = logging.getLogger("runeclaw.scan_skill")


# ── Live exchange data fetcher ───────────────────────────────────

def _closed_trades_file() -> Optional[str]:
    """The path the live executor actually writes to.

    Imported rather than re-derived. This reader spelled the path out a second
    time — `bot/closed_trades.json`, then the repo root — while the executor
    has written `$RUNECLAW_STATE_DIR/closed_trades.json` since F-14. Neither
    of those has ever existed, so every call took the "file missing" branch and
    returned an empty list, which the payload published as a real record of
    zero trades. `bot/backtest/parity.py` had the path right the whole time.

    Restating a path is the same defect as restating a CI step: the copy does
    not track the original, and nothing says so when it stops matching.
    """
    try:
        from bot.core.live_executor import _CLOSED_TRADES_FILE
        return _CLOSED_TRADES_FILE
    except Exception as exc:                      # pragma: no cover - import guard
        log.warning("closed-trade path unavailable: %s", exc)
        return None


def _first_present(row: dict, *keys: str):
    """The value of the first of ``keys`` the row carries, or None.

    The executor and the paper book name the same field differently
    (``close_price`` / ``exit_price``). The first name PRESENT is the reading,
    even when its value is None: a row that says its close price was not read
    is not priced off another field. That is `_first_attr`'s rule for the
    chat prompt's closed-trade line, over the same record.
    """
    for k in keys:
        if k in row:
            return row[k]
    return None


def _fetch_live_exchange_data() -> Optional[dict]:
    """Fetch real account balance, positions, and trade history from Bitget.
    Returns dict with equity, net_pnl, win_rate, total_trades, open_count,
    open_positions, closed_trades. Returns None on failure.

    `net_pnl` and `win_rate` are TRI-STATE: None means the record could not be
    priced, and is not the same statement as 0.
    """
    import json
    import os
    from bot.config import CONFIG
    from bot.utils.win_rate import pnl_stats, trade_pnl, win_stats
    from bot.utils.trade_filter import countable

    result: dict = {
        "equity": 0, "net_pnl": None, "win_rate": None,
        "total_trades": 0, "open_count": 0,
        "open_positions": [], "closed_trades": [],
        # "the record could not be read" vs "the record is empty". Both give
        # total_trades 0, and only one of them is a measurement.
        "closed_record_unreadable": False,
    }

    # 1. Read closed trades from disk (bot's trade log)
    trades_file = _closed_trades_file()

    closed_trades: list = []
    if not trades_file:
        result["closed_record_unreadable"] = True
    elif not os.path.exists(trades_file):
        # Genuinely absent is genuinely zero closes — the executor writes this
        # file on the first close, so a bot that has closed nothing has no
        # file. Not flagged unreadable.
        log.info("no closed-trade record yet at %s", trades_file)
    else:
        try:
            with open(trades_file) as f:
                closed_trades = json.load(f)
            if isinstance(closed_trades, dict):
                closed_trades = closed_trades.get("trades", [])
            if not isinstance(closed_trades, list):
                raise ValueError(f"expected a list, got {type(closed_trades).__name__}")
        except Exception as exc:
            log.warning("Failed to read %s: %s", trades_file, exc)
            closed_trades = []
            result["closed_record_unreadable"] = True

    # Only what counts as a trade, by the rule the website sync applies: the
    # file also holds never-filled orders (booked at pnl 0.0) and adopted
    # orphans, and the count, net and win rate below are published.
    closed_trades = countable(closed_trades)
    total = len(closed_trades)
    # Both figures come from the SAME reader, so they agree about which rows
    # were legible. The executor writes `pnl_usd`; this file used to look for
    # `net_pnl` then `pnl` and fall back to 0, so every real row summed as a
    # break-even close even on the days the path was right.
    _ps = pnl_stats(closed_trades)
    _ws = win_stats(closed_trades)
    wins = _ws["wins"]
    realized_pnl = _ps["total"]                                  # None when unpriceable
    win_rate = None if _ws["rate"] is None else _ws["rate"] * 100

    # Format closed trades for dashboard (last 20)
    for t in closed_trades[-20:]:
        _p = trade_pnl(t)
        result["closed_trades"].append({
            "symbol": t.get("symbol", ""),
            "direction": t.get("direction", t.get("side", "")),
            # The executor records the exit as `close_price` (closed_trade_row)
            # and this row read `exit_price`/`exit` only, `or 0`, so every
            # row published an exit of 0.0; the same `or 0` made an adopted
            # entry nobody stated a measured $0. A price of zero is a level
            # nobody stated: an unread price is None here, never 0.0.
            "entry_price": price_on_record(_first_present(t, "entry_price", "entry")),
            "exit_price": price_on_record(_first_present(t, "close_price", "exit_price", "exit")),
            "pnl": _p,                       # None, not 0 — see the module note
            "closed_at": t.get("closed_at", t.get("timestamp", "")),
        })

    # 2. Fetch real balance + positions from Bitget via ccxt (sync).
    # Venue-gated: when the operator trades on another venue (/venue), this
    # Bitget-keyed readout would show the WRONG account — skip it and let
    # the executor-backed displays (/livebalance, /status) be the truth.
    # The realized record on disk is venue-independent — it is what the bot
    # itself closed — so skipping the Bitget readout must not also discard it.
    # `return result` here returned the untouched defaults, which is how a
    # /venue switch alone was enough to publish "0 trades, $0.00, 0%".
    try:
        from bot.core.venues import get_venue
        if get_venue().id != "bitget":
            return _file_only_result(result, total, realized_pnl, win_rate)
    except Exception:
        pass
    try:
        import ccxt as ccxt_sync

        from bot.core.bitget_account_mode import note_classic_refusal, uta_option
        # Use the SAME credentials the live executor uses (CONFIG.exchange, which
        # _env_secret-strips surrounding quotes/whitespace) rather than raw
        # os.getenv. A quoted/whitespaced .env value authenticates fine for
        # /livebalance and /livepositions but THREW here — so this parallel
        # readout failed and the website silently fell back to the paper $10k
        # baseline while the live account was real. Also honour the sandbox flag
        # so a demo/live mismatch surfaces instead of masquerading as paper.
        exchange = ccxt_sync.bitget({
            "apiKey": CONFIG.exchange.api_key,
            "secret": CONFIG.exchange.api_secret,
            "password": CONFIG.exchange.passphrase,
            "timeout": 15000,
            "enableRateLimit": True,
            "options": {
                "defaultType": "swap",
                # Unified Trading Account mode, until Bitget has said the
                # operator's account is Classic (40084): then classic v2.
                "uta": uta_option(CONFIG.exchange.api_key),
            },
        })
        try:
            exchange.set_sandbox_mode(CONFIG.exchange.sandbox)
        except Exception:
            if CONFIG.exchange.sandbox:
                raise

        # Fetch balance (try multiple approaches for UTA compatibility)
        try:
            bal = exchange.fetch_balance({"type": "swap", "productType": "USDT-FUTURES"})
        except Exception as _bal_exc:
            # A Classic account's refusal of the unified API switches this
            # client to the classic family, which the retry below then asks.
            note_classic_refusal(exchange, _bal_exc)
            try:
                bal = exchange.fetch_balance({"type": "swap"})
            except Exception:
                bal = exchange.fetch_balance()

        # A fetch that SUCCEEDS but carries no parseable USDT total is not an
        # account with no money in it. Both reads folded to 0.0 and `equity`
        # was published as the live account balance — $0.00 on a funded
        # account, which is its own false alarm, and indistinguishable from a
        # genuinely empty one. `cb_equity = None -> "UNAVAILABLE"` further
        # down proves the right answer was known; it only fired when the whole
        # fetch was absent, never when it returned unreadable fields.
        def _usdt_total(raw):
            if isinstance(raw, dict):
                v = raw.get("total")
            else:
                v = raw
            if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        equity = _usdt_total(bal.get("USDT", {}))
        if equity is None:
            equity = _usdt_total((bal.get("total") or {}).get("USDT"))

        # Fetch open positions (try with and without productType)
        positions_read = True
        try:
            positions = exchange.fetch_positions(params={"productType": "USDT-FUTURES"})
        except Exception:
            try:
                positions = exchange.fetch_positions()
            except Exception:
                # NOT an empty book. `positions = []` rendered a failed fetch as
                # "0 open positions" and let the unrealized total below sum to
                # a confident $0 over rows nobody read.
                positions = []
                positions_read = False
        open_pos = [p for p in positions if abs(float(p.get("contracts", 0) or 0)) > 0]

        # `float(p.get("unrealizedPnl", 0) or 0)` summed every position the
        # venue did not price as break-even, and the total was shipped as
        # net_pnl -- a partial total, printed as whole, on the payload the
        # website's summary is built from. orphan_position.py already records
        # that Bitget omits this field more often than it reports a real 0.00,
        # and telegram_handler's /portfolio counts `_marked` and prints
        # "unknown" when nothing carried a mark. Same measurement, same rule.
        unrealized_pnl = 0.0
        unrealized_marked = 0
        for p in open_pos:
            raw = p.get("unrealizedPnl")
            upnl = None if raw is None else float(raw or 0)
            if upnl is not None:
                unrealized_pnl += upnl
                unrealized_marked += 1
            result["open_positions"].append({
                "symbol": p.get("symbol", "").replace(":USDT", "").replace("/", ""),
                "direction": (p.get("side", "") or "").upper(),
                "entry_price": float(p.get("entryPrice", 0) or 0),
                "contracts": float(p.get("contracts", 0) or 0),
                "notional": float(p.get("notional", 0) or 0),
                "unrealized_pnl": None if upnl is None else round(upnl, 2),
                "margin": float(p.get("initialMargin", p.get("collateral", 0)) or 0),
                "leverage": p.get("leverage", ""),
            })

        # None travels: the payload's `equity` is already a tri-state on the
        # other branch (`cb_equity = None` -> "UNAVAILABLE"), and the website
        # renders a null as "--".
        result["equity"] = None if equity is None else round(equity, 2)
        # Unrealized only joins a REALIZED total that exists. Adding it to a
        # None realized would print the open book's paper P&L as the account's
        # lifetime result — a smaller number than the truth, or a larger one,
        # and either way not the quantity the label names.
        # Unknown, never partial. One unmarked position is enough: a sum over
        # a set with an unreadable member is a bound at best, and the payload's
        # tri-state has no way to say "at least". The website already renders
        # None as "--", which is the honest thing for a number nobody has.
        unrealized_unread = len(open_pos) - unrealized_marked
        result["open_positions_unread"] = (not positions_read) or unrealized_unread > 0
        result["net_pnl"] = (None if (realized_pnl is None or not positions_read
                                      or unrealized_unread > 0)
                             else round(realized_pnl + unrealized_pnl, 2))
        result["win_rate"] = None if win_rate is None else round(win_rate, 1)
        result["total_trades"] = total
        # A positions read that failed is not an empty book. `len(open_pos)`
        # counted the `positions = []` the failed read left behind, and the
        # payload's slot chip then read "Open Positions: 0/5" in green over a
        # book nobody had looked at. None travels, as the equity does.
        result["open_count"] = len(open_pos) if positions_read else None

        log.info("Live data: equity=%s, realized=%s, %d trades (%d wins, "
                 "%d unpriced), %d open",
                 "unreadable" if equity is None else f"${equity:.2f}",
                 "unreadable" if realized_pnl is None else f"${realized_pnl:.2f}",
                 total, wins, _ws["unscored"], len(open_pos))
        return result

    except ImportError:
        log.warning("ccxt not available for sync exchange fetch")
        return _file_only_result(result, total, realized_pnl, win_rate)
    except Exception as exc:
        log.warning("Exchange fetch failed: %s", exc)
        return _file_only_result(result, total, realized_pnl, win_rate)


def _file_only_result(result: dict, total: int, realized_pnl, win_rate):
    """The exchange leg failed; publish what the trade file alone supports.

    The trade file supports the realized record and nothing about the account
    as it stands, so the equity and the open-position count are None here.
    This docstring used to say "Equity stays 0 here and the caller treats that
    as unknown", and the caller did so only while the engine's balance cache
    was fresh: with the cache stale, the 0 and the default open count of 0
    were published as the live account's balance and a flat book, and the
    slot chip read "Open Positions: 0/5" in green. Every /venue switch away
    from Bitget takes this path on every scan.
    """
    if total <= 0 and not result.get("closed_record_unreadable"):
        return None
    result["equity"] = None
    result["open_count"] = None
    result["open_positions_unread"] = True
    result["net_pnl"] = None if realized_pnl is None else round(realized_pnl, 2)
    result["win_rate"] = None if win_rate is None else round(win_rate, 1)
    result["total_trades"] = total
    return result


# ── Dashboard sync helper ─────────────────────────────────────────

def _current_strategy_mode() -> str:
    """The runtime stance ('defensive'|'balanced'|'aggressive'|'manual'),
    fail-soft to 'balanced' so a config hiccup never breaks the payload."""
    try:
        from bot.config import RUNTIME
        return str(RUNTIME.strategy_mode)
    except Exception:
        return "balanced"


def _deepscan_block(hits: list[dict], max_symbols: int = 24,
                    max_patterns: int = 4) -> list[dict]:
    """Full per-symbol pattern breakdown for the website Deep Scan view.

    The regular scan payload flattens patterns down to the top-2 names on
    high-score entry cards (dropping per-pattern confidence, the bullish/
    bearish signal, and the candle patterns entirely). This preserves the
    deep-scan readout verbatim — each chart pattern's name + signal +
    confidence, the candle chips, and the RSI/vol context — so the web can
    mirror the Telegram /deepscan card. Bounded (symbols x patterns) to keep
    the synced blob small.
    """
    out: list[dict] = []
    for h in (hits or [])[:max_symbols]:
        cps = []
        for cp in (h.get("chart_patterns") or [])[:max_patterns]:
            cps.append({
                "name": str(cp.get("name", "")),
                "signal": str(cp.get("signal", "neutral")),
                "confidence": round(float(cp.get("confidence", 0) or 0), 4),
            })
        candles = {}
        for k, v in list((h.get("candle_patterns") or {}).items())[:6]:
            candles[str(k)] = str(v)
        row = {
            "symbol": str(h.get("symbol", "")),
            "price": float(h.get("price", 0) or 0),
            "chg": round(float(h.get("chg", 0) or 0), 3),
            "rsi": round(float(h.get("rsi", 0) or 0), 1),
            "vol_spike": bool(h.get("vol_spike")),
            "score": round(float(h.get("score_norm", 0) or 0), 4),
            "tf": str(h.get("tf", "")),
            "chart_patterns": cps,
            "candle_patterns": candles,
        }
        row.update(_deepscan_reading(h))
        out.append(row)
    return out


#: The level fields a Deep Scan hit carries when it has levels: prices, a
#: ratio, two labels, an ATR multiple and a percent. No size among them.
_DEEPSCAN_LEVELS = ("entry", "stop_loss", "tp1", "tp2", "rr", "entry_offset_atr", "sl_pct")
_DEEPSCAN_BASES = ("sl_basis", "tp_basis")


def _deepscan_reading(h: dict) -> dict:
    """What the ranked sweep read for one hit, shaped for the wire.

    Only for a hit the sweep RANKED (it carries a ``direction`` key, which
    may be None for mixed). An older hit gets none of these fields rather
    than a direction or a consensus nobody computed. A figure that is not a
    finite number travels as null, and levels travel whole or not at all,
    beside the reason when there are none.
    """
    if "direction" not in h:
        return {}
    side = h.get("direction")
    raw = h.get("raw_score")
    out: dict = {
        "direction": side if side in ("LONG", "SHORT") else None,
        "consensus": _num(h.get("consensus")),
        "raw_score": raw if isinstance(raw, int) and not isinstance(raw, bool) else None,
        "score_norm": _num(h.get("score_norm")),
        "vol_ratio": (None if _num(h.get("vol_ratio")) is None
                      else round(float(h["vol_ratio"]), 2)),
    }
    if h.get("tf_conflict"):
        out["tf_conflict"] = True
    levels = {k: _num(h.get(k)) for k in _DEEPSCAN_LEVELS}
    if out["direction"] and not h.get("no_levels") and all(
            v is not None for v in levels.values()):
        out.update(levels)
        out.update({k: str(h.get(k) or "") for k in _DEEPSCAN_BASES})
    else:
        out["no_levels"] = str(h.get("no_levels") or "unread")
    return out


def _num(value) -> Optional[float]:
    """A real, finite number or None — never a coerced one. ``float(x or 0)``
    is the shape this repo's honesty gate exists to count."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _read_flag(obj, name: str) -> Optional[bool]:
    """A boolean attribute, or None when it is absent, None, or raises on
    read (``circuit_breaker_active`` is a property on a real risk engine)."""
    try:
        value = getattr(obj, name)
    except Exception:
        return None
    return None if value is None else bool(value)


def gate_block(engine) -> Optional[dict]:
    """``entry_gate``'s answer shaped for the wire, or None when it could not be
    asked at all.

    CATEGORY ONLY. This block rides the scan sync to GET /api/bot/sync/scan,
    which is `optionalAuth` and never 401s: an anonymous reader gets it, and
    ``app/lib/flight.js``'s scrub strips dollar amounts from strings and
    nothing else. With the default ``include_detail=True`` the venue-auth
    reason carried ``_safe_detail`` of the credential preflight's exception —
    the venue's host and path, in an unauthenticated response — which
    ``trade_gate``'s own docstring says must not go out that way ("Scrubbed is
    not the same as public"). /health asks for the same public form.

    ``unknown`` travels because a chip that cannot say "unread" says "clear".
    """
    try:
        from bot.core.trade_gate import entry_gate
        g = entry_gate(engine, include_detail=False)
        return {"blocked": bool(g["blocked"]), "unknown": bool(g["unknown"]),
                "reasons": [str(r) for r in g["reasons"]]}
    except Exception as exc:
        log.warning("entry gate could not be read for the scan payload: %s", exc)
        return None


def gate_rule(gate: Optional[dict], cb_active: Optional[bool]) -> dict:
    """The "can we trade" chip, three-valued.

    ``active`` is True on a POSITIVE blocker (any of the gate's five
    conditions, or the narrow breaker flag — the chip must go red on any of
    them, not just the one field), False only when the gate READ clear, and
    None when nobody could tell: the old two-valued chip rendered a gate that
    answered "unknown" as a green ✓, which is exactly the headline nobody can
    justify that ``trade_gate`` refuses to print.
    """
    reasons = [str(r) for r in ((gate or {}).get("reasons") or ())]
    if reasons:
        return {"label": "Blocked: " + "; ".join(reasons), "active": True}
    if cb_active is True:
        return {"label": "Circuit Breaker", "active": True}
    if gate is None or gate.get("unknown"):
        return {"label": "Circuit Breaker: status unreadable", "active": None}
    return {"label": "Circuit Breaker", "active": False}


def daily_pnl_rule(pnl: Optional[float], equity: Optional[float],
                   cap_pct: Optional[float], *, realized_only: bool) -> dict:
    """The daily-loss chip as the RATIO the breaker measures, never a dollar.

    The label used to be ``f"Daily PnL: ${daily_pnl:+.2f}"`` — the account's
    dollar P&L on a payload an anonymous caller can read, and the ``$+``
    spelling walked through the web's dollar scrub, whose pattern allowed a
    minus sign and not a plus. A percent of equity is what the 5% cap is a
    cap ON, and it is public-safe by this repo's rule (percent, ratio, count).

    Three answers: unread (no P&L figure), unmeasured (no equity to divide
    by — a zero denominator is not a flat day), or the ratio with the cap's
    verdict; a cap nobody could read leaves the verdict None.
    """
    head = "Daily PnL (realized today)" if realized_only else "Daily PnL"
    if pnl is None:
        return {"label": f"{head}: unread", "active": None}
    if equity is None or equity <= 0:
        return {"label": f"{head}: unmeasured (no equity to measure it against)",
                "active": None}
    pct = pnl / equity * 100.0
    if cap_pct is None:
        return {"label": f"{head}: {pct:+.1f}% of equity (cap unread)", "active": None}
    return {"label": f"{head}: {pct:+.1f}% of equity (cap {cap_pct:g}%)",
            "active": bool(pct <= -cap_pct)}


def open_positions_rule(count: Optional[int], cap: Optional[float]) -> dict:
    """The slot chip. ``count`` is None when the book was never read — in live
    mode with the venue readout AND the engine cache both unavailable the old
    chip printed ``Open Positions: 0/5 ✓``, a count of a book nobody looked at."""
    cap_txt = f"{int(cap)}" if cap is not None else "?"
    if count is None:
        return {"label": f"Open Positions: unread/{cap_txt}", "active": None}
    active = None if cap is None else bool(count >= cap)
    return {"label": f"Open Positions: {count}/{cap_txt}", "active": active}


def _setup_score_floor() -> float:
    from bot.config import CONFIG
    return float(CONFIG.scan.setup_score_floor)


#: A result scores at least this to be a setup worth a card. It is the
#: SCANNER's own score, and nothing about the risk gate: that runs at confirm
#: time, which the card's own footer says. `SCAN_SETUP_SCORE_FLOOR`, 0.55 by
#: default and held to 0.55-0.60 (it was a literal 0.4 here and, a second
#: time, in `_scan_batch`).
SETUP_SCORE_FLOOR = _setup_score_floor()

#: How many of the setups above that floor get a card. A bounded list printed
#: with no total reads as the total, so the count travels with it.
ENTRY_CARDS_SHOWN = 8


class ScoreStatus(NamedTuple):
    """What a scan score is called: the symbols table's status and label, and
    the mark the Telegram card prints beside it."""

    status: str
    label: str
    mark: str


#: Under the setup floor, the symbols table's two older steps.
_ALERT_SCORE, _WATCH_SCORE = 0.4, 0.2


def score_status(score) -> ScoreStatus:
    """One reading of a scan score, keyed off `SETUP_SCORE_FLOOR`.

    A row at 0.57 was a SETUP card (floor 0.55) beside a \u274c on Telegram
    (\u2705 was 75) and an ALERT in the website's symbols table (SETUP was
    0.60): three floors on one number (the 20 Dec 2026 /fullscan review, M4).
    """
    s = float(score)
    if s >= SETUP_SCORE_FLOOR:
        return ScoreStatus("setup", "SETUP", "\u2705")
    if s >= _ALERT_SCORE:
        return ScoreStatus("alert", "ALERT", "\u26a0\ufe0f")
    if s >= _WATCH_SCORE:
        return ScoreStatus("watch", "WATCH", "\u274c")
    return ScoreStatus("skip", "SKIP", "\u274c")


#: Which path scored a scan row (`_scan_symbol`), and why the fallback did.
SCORED_ANALYZER, SCORED_FALLBACK = "analyzer", "fallback"
FALLBACK_NO_ANALYZER = "no_analyzer"          # no analyzer was handed in
FALLBACK_ANALYZER_OFF = "analyzer_off"        # `scan_use_analyzer_engine` is off
FALLBACK_ANALYZER_RAISED = "analyzer_raised"  # its read raised
FALLBACK_NO_DIRECTION = "no_direction"        # its read named no side

#: Rows scored by each path since the process started, and each fallback's
#: reason (``"fallback:<reason>"``). Read by nobody that decides anything.
SCORING_TALLY: Counter = Counter()


def scoring_counts(rows: list[dict]) -> dict:
    """``{"analyzer", "fallback", "unrecorded"}``: how many of ``rows`` each
    path scored. A row that does not say is ``unrecorded``, never either."""
    out = {SCORED_ANALYZER: 0, SCORED_FALLBACK: 0, "unrecorded": 0}
    for r in rows:
        by = r.get("scored_by")
        out[by if by in (SCORED_ANALYZER, SCORED_FALLBACK) else "unrecorded"] += 1
    return out


def scoring_note(counts: dict) -> str:
    """The line under a scan saying the fallback scored some rows, or ``""``.
    ``counts`` is `scoring_counts`'s, which writes all three keys."""
    fb = counts[SCORED_FALLBACK]
    if not fb:
        return ""
    total = counts[SCORED_ANALYZER] + fb + counts["unrecorded"]
    return (f"\n\n<i>{fb} of {total} rows were scored by the momentum heuristic, "
            "not the analyzer.</i>")


def cap_same_direction(rows: list[dict]) -> tuple[list[dict], dict]:
    """``(kept, capped)``: at most ``CONFIG.scan.max_same_direction`` rows a
    side, in the order given (strongest first), and how many each side lost.

    Risk-clustering hygiene (the 20 Dec 2026 /fullscan review, V4): it only
    REMOVES rows. A row without a side passes through to be counted where it
    always was, and nothing a filter or a gate refused comes back. The cap is
    read from the config here and in `direction_cap_note`, never handed in,
    so the line under a card cannot name a cap other than the one applied.
    """
    from bot.config import CONFIG
    cap = int(CONFIG.scan.max_same_direction)
    shown = {"LONG": 0, "SHORT": 0}
    capped = {"LONG": 0, "SHORT": 0}
    kept: list[dict] = []
    for r in rows:
        side = r.get("dir")
        if side in shown:
            if shown[side] >= cap:
                capped[side] += 1
                continue
            shown[side] += 1
        kept.append(r)
    return kept, capped


def direction_cap_note(capped: dict) -> str:
    """The line under a scan card saying what the side cap left out, or ``""``."""
    from bot.config import CONFIG
    parts = [f"{n} more {side}" for side, n in capped.items() if n]
    if not parts:
        return ""
    return (f"\n\n<i>Not shown: {' and '.join(parts)} setup(s), past the cap of "
            f"{int(CONFIG.scan.max_same_direction)} cards a side a scan.</i>")


#: Why a row above the score floor gets no card.
FILTER_RSI, FILTER_TREND = "rsi", "trend"


def row_trend(r: dict) -> str:
    """The row's own 4h trend: ``"bullish"``, ``"bearish"`` or ``""``.

    From the bars the scan read (`scan_trend_word`): the price against the SMA50
    with the SMA20 on the same side. A row with no SMA50 has no trend."""
    from bot.risk.scan_gate_scope import scan_trend_word
    return scan_trend_word(_num(r.get("price")), _num(r.get("sma20")),
                      _num(r.get("sma50")))


def setup_refusal(r: dict, cfg=None) -> Optional[str]:
    """Why this row is not a setup although it cleared the score floor, or None.

    * `FILTER_RSI`: a LONG above ``rsi_long_max`` on the 4h RSI, or a SHORT
      below ``rsi_short_min``. A row whose RSI was not read is not refused
      for it: an unread RSI is not an overbought one.
    * `FILTER_TREND` (only with ``SCAN_TREND_ALIGN_ENABLED``): the row's 4h
      trend was read and opposes its side. No trend read, no refusal.
    """
    if cfg is None:
        from bot.config import CONFIG
        cfg = CONFIG.scan
    side = r.get("dir")
    rsi = _num(r.get("rsi"))
    if rsi is not None:
        if side == "LONG" and rsi > float(cfg.rsi_long_max):
            return FILTER_RSI
        if side == "SHORT" and rsi < float(cfg.rsi_short_min):
            return FILTER_RSI
    if cfg.trend_align_enabled is True:
        trend = row_trend(r)
        if (trend == "bearish" and side == "LONG") or (trend == "bullish" and side == "SHORT"):
            return FILTER_TREND
    return None


def split_setups(rows: list[dict], cfg=None) -> tuple[list[dict], dict]:
    """``(setups, dropped)``: the rows that are setups, in order, and how
    many each filter dropped. A dropped row is counted, never just absent."""
    kept: list[dict] = []
    dropped = {FILTER_RSI: 0, FILTER_TREND: 0}
    for r in rows:
        why = setup_refusal(r, cfg)
        if why is None:
            kept.append(r)
        else:
            dropped[why] += 1
    return kept, dropped


def filter_note(dropped: dict) -> str:
    """The line under a scan card saying what the filters dropped, or ``""``."""
    from bot.config import CONFIG
    parts = []
    if dropped.get(FILTER_RSI):
        parts.append(f"{dropped[FILTER_RSI]} past the RSI limit for their side "
                     f"(no long above {CONFIG.scan.rsi_long_max:g}, no short "
                     f"below {CONFIG.scan.rsi_short_min:g})")
    if dropped.get(FILTER_TREND):
        parts.append(f"{dropped[FILTER_TREND]} against their 4h trend")
    return ("\n\n<i>Not shown: " + "; ".join(parts) + ".</i>") if parts else ""


def row_levels(r: dict) -> Optional[ScanLevels]:
    """The card levels for a scan row (`scan_levels`), from the row's own
    price, ATR and closed bars. None when the row has no side or no ATR."""
    return scan_levels(r.get("dir"), _num(r.get("price")), _num(r.get("atr")),
                       highs=r.get("bar_highs"), lows=r.get("bar_lows"))


def _card_gates(r: dict, costed, engine) -> list[dict]:
    """The six gate badges for a card (`card_gate_badges`), or [] when they
    could not be built: a card without badges, never a card that is not sent.
    ``costed`` is the card's own `net_reward_risk`, so the R:R badge reads
    the ratio after fees the card prints."""
    try:
        from bot.risk.scan_gate_scope import card_gate_badges
        return card_gate_badges(
            direction=r["dir"], score=_num(r.get("score")), costed=costed,
            htf_trend=row_trend(r), symbol=r["sym"],
            order_flow=getattr(getattr(engine, "risk", None), "_order_flow", None))
    except Exception as exc:  # noqa: BLE001 -- badges are a reading beside the card
        log.warning("scan card gate badges unavailable: %s", type(exc).__name__)
        return []


def _build_scan_payload(results: list[dict], engine=None,
                        deepscan_hits: "list[dict] | None" = None,
                        *, scanned: bool = True) -> dict:
    """Convert raw scan results into the website dashboard schema and push.

    Transforms _scan_symbol() dicts into the format expected by the War Room:
    regime, symbols, entry_cards, key_call, circuit_breaker.

    ``deepscan_hits`` (only passed by the /deepscan path) adds a ``deepscan``
    block carrying the full per-symbol chart+candle pattern breakdown so the
    website can render the same card as Telegram. Absent for regular scans.

    ``scanned=False`` IS THE AUTONOMOUS CYCLE'S SUMMARY PUSH, which calls this
    with no results at all to refresh the circuit-breaker block and the regime
    (`_push_scan_summary_to_website`, whose own docstring says the rest would
    "stay placeholder"). It then sent ``entry_cards: []`` and ``symbols: {}``,
    and the ingest replaces the stored scan wholesale -- so the last manual
    `/scan`'s cards were wiped within a cycle and the panel printed "No
    qualifying setups in the last scan -- the gate is doing its job": a claim
    about the RISK GATE, assembled from a payload that ran no scan. Those two
    blocks are OMITTED here rather than sent empty, because an empty list is a
    scan that found nothing and this is not a scan.

    ``entry_cards_read`` is why there are no cards, which the panel had to
    guess. It rides on every payload: the count that was scanned, the count
    above `SETUP_SCORE_FLOOR`, the count shown, and the two READ FAILURES the
    loop below skips a candidate for -- an ATR it could not read and a
    direction it could not read. A candidate dropped for an unreadable ATR is
    a failed read, not a gate: before `record_atr` kept significant digits,
    every sub-cent asset recorded `0.0` and was skipped here, and the panel
    reported that as a risk control working.
    """
    from bot.config import CONFIG

    now = datetime.now(UTC)

    # ── Regime from BTC ──
    # Only from an RSI somebody MEASURED. /pro_scan's rows used to carry a
    # stamped `rsi: 50.0`, and this derived "NEUTRAL, score 0.0" from it with
    # the gate set to BTC's price -- which the website reads as a regime that
    # was read. A BTC row with no RSI leaves the regime unread (gate 0), the
    # same as no BTC row.
    btc = next((r for r in results if "BTC" in r["sym"]), None)
    btc_rsi = _num(btc.get("rsi")) if btc else None
    regime = {"label": "NEUTRAL", "score": 0.0, "gate": 0, "long_short": "", "funding": ""}
    if btc and btc_rsi is not None:
        regime["gate"] = btc["price"]
        # ONE continuous, monotone score, g = clip((RSI - 50) / 30, -1, 1).
        # It used to be (RSI - 50) / 50 inside 40..60 and (RSI - 50) / 30
        # outside, so it jumped from 0.20 to 0.33 at RSI 60 (and back at 40).
        # The label is the outer thirds of that scale, on the row's own side.
        g = max(-1.0, min(1.0, (btc_rsi - 50.0) / 30.0))
        regime["score"] = g
        if g >= 1.0 / 3.0 and btc["dir"] == "LONG":
            regime["label"] = "BULLISH"
        elif g <= -1.0 / 3.0 and btc["dir"] == "SHORT":
            regime["label"] = "BEARISH"
        else:
            regime["label"] = "NEUTRAL"

    # ── Circuit breaker from engine + real exchange data ──
    cb_rules = []
    # `cb_equity = 0` was the last non-tri-state value in a payload whose own
    # comment two lines down reads "None until something measures them", and
    # whose publication site is annotated "Tri-state, all the way to the
    # browser". A scan that reached the payload without touching either branch
    # below published $0.00 as the account's equity. Both falsy, so the
    # `not cb_equity` check below is unchanged.
    cb_equity: Optional[float] = None
    # None until something measures them. They start as 0 nowhere, because a
    # scan that reaches the payload without touching either branch below would
    # otherwise publish "$0.00 net, 0% win rate" as the engine's record.
    cb_net_pnl = None
    cb_win_rate = None
    cb_total_trades = 0
    cb_record_unreadable = False
    # The open book is a second source with its own flag. The card used to
    # read one flag for both and said "The closed-trade record could not be
    # read" when the record read fine and a position or its mark had not.
    cb_open_book_unread = False
    cb_open_count: Optional[int] = 0
    cb_open_positions = []  # Actual position details for dashboard
    cb_closed_trades = []   # Recent closed trades for dashboard

    # Try to get REAL exchange data first (live mode)
    _live_mode = not CONFIG.simulation_mode and CONFIG.live_trading_enabled
    live_data_loaded = False
    live_unavailable = False
    if _live_mode:
        try:
            live_data = _fetch_live_exchange_data()
            if live_data:
                cb_equity = live_data["equity"]
                cb_net_pnl = live_data["net_pnl"]
                cb_win_rate = live_data["win_rate"]
                cb_total_trades = live_data["total_trades"]
                cb_open_count = live_data["open_count"]
                cb_open_positions = live_data.get("open_positions", [])
                cb_closed_trades = live_data.get("closed_trades", [])
                cb_record_unreadable = bool(live_data.get("closed_record_unreadable"))
                cb_open_book_unread = bool(live_data.get("open_positions_unread"))
                live_data_loaded = True
                log.info("Live exchange data loaded: equity=%s, %d trades, %s open",
                         "unread" if cb_equity is None else f"${cb_equity:.2f}",
                         cb_total_trades,
                         "unread" if cb_open_count is None else cb_open_count)
        except Exception as exc:
            log.warning("Failed to fetch live exchange data: %s", exc)

    if _live_mode and (not live_data_loaded or not cb_equity):
        # Venue-aware fallback: prefer the engine's live-balance cache, which
        # the engine tick refreshes every cycle through the AUTHENTICATED live
        # executor — the same path that actually places trades. The parallel
        # Bitget-only readout above fails independently of it (vault-restored
        # creds it can't see, a /venue switch, UTA balance quirks), which left
        # the dashboard stuck on "balance unavailable" while the bot traded
        # fine. Never fabricates: an empty cache still reports unavailable.
        try:
            # Age-gated: a direct _live_balance_cache read presented an
            # hours-old number as the live account when venue fetches kept
            # failing (the tick stops advancing the timestamp but the dict
            # keeps its last value). Stale → None → the unavailable path
            # below, which the dashboard renders honestly.
            _fn = getattr(engine, "live_balance_cached", None) if engine else None
            cache = _fn() if callable(_fn) else None
            total = float(cache.get("total", 0) or 0) if isinstance(cache, dict) else 0.0
            if total > 0:
                cb_equity = round(total, 2)
                if not cb_open_positions:
                    ex_pos = list(getattr(getattr(engine, "live_executor", None),
                                          "open_positions", []) or [])
                    for p in ex_pos:
                        cb_open_positions.append({
                            "symbol": str(getattr(p, "symbol", "") or "").replace("/", ""),
                            "direction": str(getattr(p, "direction", "") or "").upper(),
                            "entry_price": float(getattr(p, "entry_price", 0) or 0),
                            "contracts": float(getattr(p, "quantity", 0) or 0),
                            "notional": float(getattr(p, "quantity", 0) or 0)
                                        * float(getattr(p, "entry_price", 0) or 0),
                            # NOT 0.0. These are not failed reads, they were
                            # CONSTANTS: this fallback builds rows from the
                            # executor's own book when the venue readout
                            # failed, so it knows the symbol, side, entry and
                            # size and knows NOTHING about the live mark or
                            # the margin posted. Publishing 0.0 told the
                            # dashboard every open position sat exactly at
                            # break-even with no margin committed.
                            #
                            # The honest shape is 200 lines up in this same
                            # file, under a comment reading "Unknown, never
                            # partial... The website already renders None as
                            # `--`".
                            "unrealized_pnl": None,
                            "margin": None,
                            "leverage": "",
                        })
                    cb_open_count = len(cb_open_positions)
                    # The executor's own book: which positions, but no mark.
                    cb_open_book_unread = cb_open_book_unread or bool(cb_open_positions)
                live_data_loaded = True
                log.info("Live equity from engine balance cache: $%.2f "
                         "(parallel exchange readout unavailable)", total)
        except Exception as exc:
            log.debug("Engine balance-cache fallback failed: %s", exc)

    if _live_mode and (not live_data_loaded or cb_equity is None):
        # Live mode but the exchange balance could not be read. Do NOT
        # masquerade the $10k paper baseline as the live account (that made the
        # website show paper while the real account was live) — flag it
        # unavailable so the dashboard shows the truth.
        #
        # `live_data_loaded` says the readout RETURNED, not that it read a
        # balance: the file-only result returns the realized record with no
        # balance at all, and a readout whose fetch answered with no USDT
        # total returns None for it. With the cache stale neither reaches a
        # balance, and the flag stayed False over an equity nobody read.
        live_unavailable = True
        cb_equity = None
        if not live_data_loaded:
            # No readout returned and no cache stood in, so nothing looked at
            # the book. The count's initial 0 would publish a flat book: the
            # file-only result sends None for this, and a readout that failed
            # on a bot with no closed trades returns nothing at all, which
            # left the 0 standing.
            cb_open_count = None
            cb_open_book_unread = True
        log.warning("Live telemetry: exchange balance unavailable — marking the "
                    "live account UNAVAILABLE rather than reporting paper equity.")
    elif engine and not live_data_loaded:
        # Genuine paper mode — the paper portfolio IS the account.
        try:
            portfolio = engine.portfolio
            state = portfolio.snapshot()
            cb_equity = state.equity_usd
            cb_open_count = state.open_positions
            # Compute stats from portfolio history
            history = list(portfolio._history) if hasattr(portfolio, '_history') else []
            cb_total_trades = len(history)
            # getattr(..., 0) makes an ABSENT net_pnl a non-win in a full-set
            # denominator -- the same shape as the live sites, one attribute
            # over.
            #
            # The RATE was cured here and the TOTAL beside it was not, which is
            # the failure win_rate.py's own docstring warns about. `TradeExecution`
            # has `pnl`, `gross_pnl` and `commission` and NO `net_pnl`, so
            # `sum(getattr(t, 'net_pnl', 0) ...)` was not a defensive default —
            # it was 0.0 for every paper book the dashboard has ever shown.
            from bot.utils.win_rate import pnl_stats as _pnl_stats
            from bot.utils.win_rate import win_stats as _win_stats
            _ws = _win_stats(history)
            _ps = _pnl_stats(history)
            wins = _ws["wins"]
            cb_win_rate = None if _ws["rate"] is None else _ws["rate"] * 100
            cb_net_pnl = _ps["total"]
        except Exception as exc:
            log.warning("Paper portfolio data unavailable: %s", exc)

    # ── The gate and the three chips, each read on its own ──
    # This chip is read as "can we trade". circuit_breaker_active answers
    # something narrower — daily_loss / drawdown / streak / manual — so the
    # dashboard showed a green ✓ Circuit Breaker while the warning-rate
    # breaker was rejecting every live entry; entry_gate carries the whole
    # list (kill switch, both breakers, the venue auth halt). One raise used
    # to drop every chip at once, so a snapshot that could not be taken also
    # deleted the gate reading that had nothing to do with it.
    # ── The backstop block for the website's risk panel ──
    # Present in EVERY payload this build makes: an absent key means an older
    # build, and the UNREADABLE marker means this one could not assemble the
    # reading — two events the panel keeps apart, because one is fixed by a
    # redeploy and the other by looking at the risk engine.
    from bot.formatters.risk_backstop import UNREADABLE as _BS_UNREADABLE
    from bot.formatters.risk_backstop import backstop_block
    _bs: dict = dict(_BS_UNREADABLE)
    cb_gate: Optional[dict] = None
    if engine:
        cb_gate = gate_block(engine)
        _risk = getattr(engine, "risk", None)
        cb_rules.append(gate_rule(cb_gate, _read_flag(_risk, "circuit_breaker_active")))
        _risk_cfg = getattr(CONFIG, "risk", None)
        _cap_pct = _num(getattr(_risk_cfg, "max_daily_loss_pct", None))
        if _live_mode:
            # The paper snapshot's daily_pnl is ~0 in live mode because live
            # fills never touch the paper book (risk_engine.py, DAILY_LOSS),
            # and this chip printed it beside the LIVE equity: a flat day on
            # an account that may have lost 4%. The breaker's own accumulator
            # is the reading, realized only, and the chip says so.
            _fn = getattr(_risk, "live_daily_pnl_today", None)
            try:
                _live_daily = _num(_fn()) if callable(_fn) else None
            except Exception:
                _live_daily = None
            cb_rules.append(daily_pnl_rule(_live_daily, cb_equity, _cap_pct, realized_only=True))
        else:
            try:
                _st = engine.portfolio.snapshot()
                _daily = _num(getattr(_st, "daily_pnl", None))
                _eq = _num(getattr(_st, "equity_usd", None))
            except Exception as exc:
                log.warning("paper snapshot unavailable for the daily-loss chip: %s", exc)
                _daily, _eq = None, None
            cb_rules.append(daily_pnl_rule(_daily, _eq, _cap_pct, realized_only=False))
        _count = cb_open_count if isinstance(cb_open_count, int) and not isinstance(cb_open_count, bool) else None
        _slot_count = None if (_live_mode and not live_data_loaded) else _count
        cb_rules.append(open_positions_rule(
            _slot_count, _num(getattr(_risk_cfg, "max_open_positions", None))))
        # The count the slot chip reads is the count the backstop reads: a
        # live book nobody could read stays None on both, never the paper
        # number under the live cap.
        _bs = backstop_block(engine, open_count=_slot_count, gate=cb_gate)

    # ── Symbols table ──
    symbols = {}
    for r in results:
        sym_key = r["sym"].replace("/", "")
        score = r["score"]
        # The card floor, not a second one: a row with a card is a SETUP here.
        status, label, _mark = score_status(score)

        # Book ratio from vol_ratio. None when nobody measured one: `or 1.0`
        # read an absent ratio -- and a measured 0.0 -- as exactly average.
        vr = _num(r.get("vol_ratio"))
        book_ratio = None if vr is None else round(vr, 2)
        # `"BID" if dir == "LONG" else "ASK"` put every non-LONG row on the
        # ask. A side is a claim; a direction nobody determined has no side.
        _d = r["dir"]
        book_side = "BID" if _d == "LONG" else "ASK" if _d == "SHORT" else None

        symbols[sym_key] = {
            "book_ratio": book_ratio,
            "book_side": book_side,
            "status": status,
            "status_label": label,
            "price": r["price"],
            "rsi": r["rsi"],
            "score": score,
            "direction": r["dir"],
            "vol_ratio": vr,
            "atr": _num(r.get("atr")),
        }

    # ── Entry cards (top setups only) ──
    entry_cards = []
    setups = [r for r in results if r["score"] >= SETUP_SCORE_FLOOR]
    # The RSI ceiling and floor, and the optional trend filter. Counted, so
    # the panel can say a row was filtered rather than that none qualified.
    eligible, filtered = split_setups(setups)
    # At most `max_same_direction` cards a side, counted (V4).
    eligible, side_capped = cap_same_direction(eligible)
    no_atr = no_direction = 0
    from bot.config import CONFIG as _CFG
    _rests_until = None
    if _CFG.scan.limit_expiry_bar_tied is True:
        from bot.core.bar_expiry import bar_tied_expiry_ts
        _rests_until = datetime.fromtimestamp(
            bar_tied_expiry_ts(now.timestamp()), tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
    for r in eligible[:ENTRY_CARDS_SHOWN]:
        # No card off a volatility nobody measured. A 2%-of-price "ATR" stood
        # in for a missing one, so /pro_scan's rows (which measure no ATR)
        # were sealed as calls with levels no scan computed.
        atr = _num(r.get("atr"))
        if atr is None or atr <= 0:
            no_atr += 1
            continue

        # The ENTRY must be the same number Telegram publishes. This card
        # once stored the raw spot price while the scan message advertised a
        # pullback entry, so the sealed record described a call no user was
        # ever shown. Both read `row_levels` now: one function, not two
        # copies of a formula that happen to agree.
        # OMITTED, NOT GUESSED. Entry, stop and both targets are all placed
        # RELATIVE TO A SIDE — the `else` arm here put the stop above the
        # price and the targets below it. Publishing that for a symbol whose
        # direction came from an unreadable 24h move is not a mislabelled
        # card, it is a trade plan with the stop on the wrong side. There is
        # no honest card to build without a direction, so no card is built.
        if r["dir"] not in ("LONG", "SHORT"):
            no_direction += 1
            continue
        levels = row_levels(r)
        if levels is None:
            # A price or an ATR that makes no levels is the same failed read
            # as no ATR at all.
            no_atr += 1
            continue
        entry, sl, tp1, tp2 = levels.entry, levels.stop, levels.tp1, levels.tp2
        # Read off the levels: it differs from card to card now.
        rr = round(levels.rr, 2)

        # Patterns as trigger description
        vr = _num(r.get("vol_ratio"))
        _rsi_s = "unread" if _num(r.get("rsi")) is None else str(r["rsi"])
        _vol_s = "unread" if vr is None else f"{vr:.1f}x"
        pat_names = [p["name"] for p in r.get("patterns", [])[:2]]
        trigger = ", ".join(pat_names) if pat_names else f"RSI {_rsi_s}, Vol {_vol_s}"

        # The margin per $100 notional at the configured leverage, the one
        # leverage the Telegram card states. It read 5 ("at 20x") beside a
        # default of 10x.
        margin = round(100.0 / float(_CFG.exchange.default_leverage), 2)
        costed = net_reward_risk(entry, sl, tp1, order_type="limit")

        entry_cards.append({
            "symbol": r["sym"].replace("/USDT", ""),
            "direction": r["dir"],
            "score": r["score"],
            "entry": str(entry),
            "stop_loss": str(sl),
            "tp1": str(tp1),
            "tp2": str(tp2),
            "margin": str(margin),
            "rr": str(rr),
            # What the fees leave of it. The card's entry is a pullback below
            # (above) the market, a resting limit, so it is priced at the
            # maker rate, as the scan message prices it.
            **rr_fields(costed),
            "book_ratio": None if vr is None else round(vr, 2),
            "trigger": trigger,
            "thesis": f"{r['dir']} bias | RSI {_rsi_s} | Score {r['score']:.0%} | Vol {_vol_s} avg",
            # How the levels were placed, so the card can say it: the
            # pullback in ATRs, what the stop and the first target came from,
            # and the stop's distance as a percent of the entry.
            "entry_offset_atr": levels.offset_atr,
            "sl_basis": levels.sl_basis,
            "tp_basis": levels.tp_basis,
            "sl_pct": round(levels.stop_pct, 3),
            # The first target sits past the extreme of the bars its
            # structure target reads: tagged, never refused (M6).
            "tp1_past_extreme": levels.tp1_past_extreme,
            "rsi": _num(r.get("rsi")),
            # When a paper limit placed now would stop resting, and by which
            # rule. Omitted with the bar-tied rule off.
            **({"limit_rests_until": _rests_until, "expiry_basis": "bar_tied"}
               if _rests_until else {}),
            # What the paper gate would say of this card as it stands.
            "gates": _card_gates(r, costed, engine),
        })

    # ── Key call narrative ──
    if results:
        # `shorts = len(results) - longs` counted every undetermined row as a
        # short and fed it straight to the market-bias headline below.
        longs = sum(1 for r in results if r["dir"] == "LONG")
        shorts = sum(1 for r in results if r["dir"] == "SHORT")
        top3 = results[:3]
        top_names = ", ".join(r["sym"].replace("/USDT", "") for r in top3)
        bias = "LONG" if longs > shorts else "SHORT" if shorts > longs else "MIXED"
        key_call = (
            f"<b>Market bias: {bias}</b> ({longs}L / {shorts}S across {len(results)} symbols)\n"
            f"Top movers: {top_names}\n"
        )
        if btc:
            _br = "unread" if btc_rsi is None else f"{btc_rsi:.0f}"
            key_call += f"BTC RSI: {_br} | Price: ${btc['price']:,.2f}\n"
        key_call += f"Scanned at {now.strftime('%H:%M UTC')}"
    else:
        key_call = "No scan data available."

    macro = _macro_block()

    return {
        "regime": regime,
        "circuit_breaker": {
            "rules": cb_rules,
            # entry_gate's structured answer — blocked / unknown / reasons —
            # category-only (see gate_block). None when it could not be asked.
            "gate": cb_gate,
            "equity": cb_equity,
            # Tri-state, all the way to the browser. `round(None, 2)` would
            # raise and `cb_net_pnl or 0` would fabricate, so neither: null
            # travels, and the dashboard renders it as "—".
            "net_pnl": None if cb_net_pnl is None else round(cb_net_pnl, 2),
            "win_rate": None if cb_win_rate is None else round(cb_win_rate, 1),
            "record_unreadable": cb_record_unreadable,
            "open_book_unread": cb_open_book_unread,
            "total_trades": cb_total_trades,
            "open_count": cb_open_count,
            "open_positions": cb_open_positions,
            "closed_trades": cb_closed_trades,
            "live_mode": not CONFIG.simulation_mode and CONFIG.live_trading_enabled,
            "live_unavailable": live_unavailable,
            # Agent stance (RUNTIME.strategy_mode) so the website's "Your
            # agent" panel can show the posture the engine is trading with.
            "strategy_mode": _current_strategy_mode(),
            "backstop": _bs,
        },
        # OMITTED, NOT SENT EMPTY, when no scan ran. An empty list is a scan
        # that found nothing; an absent block is a push that scanned nothing,
        # and the ingest carries the last real scan's blocks forward rather
        # than letting a summary push wipe them.
        **({"symbols": symbols, "entry_cards": entry_cards} if scanned else {}),
        # WHY there are no cards, so no reader has to guess. It describes THE
        # SCAN THAT PRODUCED THE CARDS BESIDE IT, so it travels with them: a
        # summary push emits none, and the ingest carries the last real scan's
        # three blocks forward together. Its own reading here would have
        # replaced the real one while the cards were carried forward, which is
        # the counts and the list describing two different scans.
        #
        # Its PRESENCE is the fact that a scan ran; there is no `scanned` field,
        # because a field this build always sets to one value is a field nobody
        # reads. The counts are the scanner's own floor and the two READ
        # FAILURES the card loop skips a candidate for.
        **({"entry_cards_read": {
            "results": len(results),
            "above_floor": len(setups),
            "considered": min(len(eligible), ENTRY_CARDS_SHOWN),
            "cards": len(entry_cards),
            "no_atr": no_atr,
            "no_direction": no_direction,
            # Rows above the floor that a filter dropped before the cards.
            "rsi_filtered": filtered[FILTER_RSI],
            "trend_filtered": filtered[FILTER_TREND],
            "floor": SETUP_SCORE_FLOOR,
            "shown_max": ENTRY_CARDS_SHOWN,
            # Setups past the cap a side, and the cap (V4).
            "direction_capped": sum(side_capped.values()),
            "same_direction_max": int(_CFG.scan.max_same_direction),
            # Which path scored the scanned rows (M5).
            "scored_by": scoring_counts(results),
        }} if scanned else {}),
        "key_call": key_call,
        "features": _build_features_block(engine),
        "timestamp": now.strftime("%Y-%m-%d %H:%M UTC"),
        # Macro event-calendar snapshot for the website's Macro AI page (risk
        # state + next high-impact event). Telemetry-only + fail-open: omitted
        # entirely when the builder returns None.
        **({"macro": macro} if macro else {}),
        # Deep-scan pattern readout (only on the /deepscan path) so the website
        # can mirror the Telegram card: full chart+candle breakdown per symbol.
        **({"deepscan": {
            "hits": _deepscan_block(deepscan_hits),
            "count": len(deepscan_hits or []),
            "tf": (deepscan_hits[0].get("tf") if deepscan_hits else ""),
            "generated_at": now.strftime("%Y-%m-%d %H:%M UTC"),
        }} if deepscan_hits else {}),
        # The live v2.1 reading, as the signal feed made it. OMITTED when the
        # feed holds none: the ingest keeps the last one it was sent, and the
        # reading's own deadline says when it stopped being current.
        **v21_block(engine),
    }


def v21_block(engine) -> dict:
    """``{"v21": snapshot}`` when the signal feed on ``engine`` holds a reading.

    The snapshot is forwarded whole: sides, public prices, a ratio and times,
    with no size and no order on it (``bot/core/v21/snapshot.py`` refuses a
    row with a key it does not publish). ``{}`` when no feed runs on the
    engine or it has not read yet. Nothing is fetched here.
    """
    snapshot = held_snapshot(engine)
    return {} if snapshot is None else {"v21": snapshot}


def _macro_block() -> Optional[dict]:
    """Macro event-calendar snapshot for the website (telemetry-only, fail-open).

    Read-only: builds a fresh ``MacroCalendar`` (the same hardcoded schedule the
    risk engine gates on) and serialises its current risk-state plus the next
    high-impact event, so the Macro AI page can show a countdown and an
    event-risk banner. This NEVER affects trading — it is display data added to
    the scan sync payload, and ANY failure returns None so the block is simply
    omitted (the web side already renders a "no calendar yet" fallback).
    """
    try:
        from bot.macro.calendar import MacroCalendar, macro_state_words

        calendar = MacroCalendar()
        snap = calendar.evaluate()
        has_events = bool(calendar.has_events())

        def _ev(ev) -> Optional[dict]:
            if not ev:
                return None
            return {
                "type": ev.event_type.value,
                "label": ev.label,
                "scheduled_utc": ev.scheduled_utc.astimezone(UTC).isoformat(),
                "impact": ev.impact,
            }

        return {
            "state": snap.state.value,
            "stale": bool(snap.stale),
            # One state word hides three conditions: a CRASHED evaluation and
            # an EXHAUSTED schedule both say BLACKOUT, and an EMPTY calendar
            # says NORMAL — a confident all-clear from no data, by
            # calendar.py's own docstring. The browser rendered all of them as
            # the state alone. `reading` is macro_state_words, the one
            # sentence every other surface prints for these, so the website
            # does not grow a second copy of the vocabulary.
            "unreadable": bool(getattr(snap, "unreadable", False)),
            "has_events": has_events,
            "reading": macro_state_words(snap, has_events),
            "next_event": _ev(snap.next_event),
            "active_event": _ev(snap.active_event),
            "seconds_until_next": (
                int(snap.time_until_next.total_seconds())
                if snap.time_until_next is not None else None
            ),
            "evaluated_at": snap.evaluated_at.astimezone(UTC).isoformat(),
        }
    except Exception:
        log.debug("macro block build failed", exc_info=True)
        return None


def _build_features_block(engine=None) -> dict:
    """Engine-module telemetry for the website dashboard (fail-open).

    Surfaces the newer bot features (venue, funding clock, equity throttle,
    entry timing, shadow book, catalog watch) so the web UI can render live
    panels. Every sub-dict is built in its own try/except: a missing attr on
    a partial engine (tests, early startup) yields an absent key, never an
    exception — the payload rides the existing scan sync verbatim.
    """
    from bot.config import CONFIG

    features: dict = {}

    try:
        venue = getattr(getattr(engine, "live_executor", None), "_venue", None)
        if venue is not None:
            features["venue"] = {
                "id": getattr(venue, "id", "unknown"),
                "name": getattr(venue, "display_name", None) or getattr(venue, "id", "unknown"),
            }
    except Exception:
        pass

    try:
        from bot.risk.funding_clock import seconds_to_settlement
        features["funding_clock"] = {
            "enabled": bool(CONFIG.risk.funding_clock_gate_enabled),
            "seconds_to_settlement": int(seconds_to_settlement(time.time())),
            "window_min": CONFIG.risk.funding_clock_window_min,
        }
    except Exception:
        pass

    try:
        features["equity_throttle"] = engine.risk.equity_throttle_state()
    except Exception:
        pass

    try:
        regimes = str(getattr(CONFIG.execution, "entry_timing_regimes", "") or "")
        features["entry_timing"] = {
            "enabled": bool(CONFIG.execution.entry_timing_enabled),
            "regimes": [r.strip() for r in regimes.split(",") if r.strip()],
        }
    except Exception:
        pass

    try:
        if getattr(CONFIG, "shadow_book_enabled", False):
            from bot.core.shadow_book import SHADOW_BOOK
            report = SHADOW_BOOK.gate_report()
            features["shadow_book"] = {
                "counts": SHADOW_BOOK.counts(),
                # Cap rows — scan_cache is one JSON blob.
                "gates": [{"gate": g, **stats}
                          for g, stats in list(report.items())[:12]],
            }
    except Exception:
        pass

    try:
        watch = getattr(getattr(engine, "scanner", None), "_catalog_watch", None)
        if watch is not None and getattr(CONFIG, "catalog_watch_enabled", False):
            features["catalog_watch"] = {"recent": watch.recent(10)}
    except Exception:
        pass

    try:
        # The analyze-budget forecast (engine._forecast_analyze_capacity):
        # whether the scan universe fits the phase cap at the last MEASURED
        # rate. /status and /health carry it; the website is the primary
        # surface and must too. Absent when unmeasured — the forecast is
        # None until a batch has run, and a zeroed placeholder here would
        # read as "measured, and fine".
        cap = getattr(engine, "_analyze_capacity", None)
        if isinstance(cap, dict):
            features["analyze_capacity"] = cap
    except Exception:
        pass

    try:
        # Which of the proactive monitor's checks are DOWN. The monitor
        # isolates each check and counts the ones that raise; /status and
        # /health say it, and the website's engine panel has to as well,
        # or "Engine LIVE" reads as "and its alerting works". Present only
        # when a monitor is attached: an empty list is its real answer,
        # an absent key is nobody asked.
        mon = getattr(engine, "_proactive_monitor", None)
        if mon is not None:
            features["monitor_checks_down"] = sorted(
                str(k) for k in mon.check_failures())
    except Exception:
        pass

    return features


def _facts_digest(card: dict) -> str:
    """6 hex chars over a scan card's decision facts — entry/stop/target.

    Deterministic and pure: re-pushing the SAME card yields the same digest
    (so the stream row stays idempotent), while a genuinely different call in
    the same minute gets its own key instead of overwriting its predecessor.
    """
    import hashlib
    raw = "|".join(str(card.get(k, "")) for k in ("entry", "stop_loss", "tp1"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]


def _scan_signal_rows(payload: dict) -> list[dict]:
    """Map a scan payload's entry_cards into signal-stream rows (pure)."""
    regime = ""
    try:
        regime = str((payload.get("regime") or {}).get("label", "") or "")
    except Exception:
        regime = ""
    ts = str(payload.get("timestamp", "") or "")
    # The window a follower may act in (`signal_expires_at`): the scan's own
    # minute plus the bot's idea TTL. A stamp that does not parse states none,
    # so the row is never read as live.
    try:
        from datetime import UTC, datetime

        from bot.utils.website_sync import signal_expires_at

        expires = signal_expires_at(
            datetime.strptime(ts, "%Y-%m-%d %H:%M UTC").replace(tzinfo=UTC))
    except (ValueError, ImportError):
        expires = ""
    # Compact, stable-per-(symbol,direction,scan) key so re-pushing the same scan
    # signal UPSERTs (carries an outcome later) instead of duplicating.
    ts_key = "".join(ch for ch in ts if ch.isalnum())
    rows = []
    # The scan timestamp is minute-resolution, so (symbol, direction, minute)
    # is NOT unique: two scans inside the same minute produce the same key and
    # the website UPSERTs the second onto the first — silently dropping a call
    # that Telegram already published, receipt and all. These rows are
    # NEW-only (outcomes attach to the engine's own idea.id stream, never
    # here), so the key can safely carry a short digest of the decision facts:
    # the same call re-pushed keeps its key, a different call gets its own.
    for c in payload.get("entry_cards", []) or []:
        sym = c.get("symbol", "")
        direction = c.get("direction", "")
        if not sym or not direction:
            continue
        try:
            score = float(c.get("score", 0) or 0)
        except (TypeError, ValueError):
            score = 0.0
        rows.append({
            "signal_key": f"{sym}-{direction}-{ts_key}-{_facts_digest(c)}",
            "symbol": sym,
            "direction": direction,
            "confidence": score,          # scan score is a 0..1 confidence proxy
            "score": score,
            "pattern": c.get("trigger") or None,
            "regime": regime,
            "entry_price": float(c.get("entry", 0) or 0),
            "stop_loss": float(c.get("stop_loss", 0) or 0),
            "take_profit": float(c.get("tp1", 0) or 0),
            "rr": float(c.get("rr", 0) or 0),
            # Carried as the card states them; a card written before them
            # carries neither, and the row says nothing about fees.
            "net_rr": c.get("net_rr"),
            "rr_fee_losing": c.get("rr_fee_losing"),
            "thesis": c.get("thesis", "") or "",
            "status": "NEW",
            "pnl": None,
            "created_at": ts,
            "resolved_at": "",
            "expires_at": expires,
        })
    return rows


def _scan_verify_links(payload: dict) -> dict:
    """(symbol, direction) -> public verify URL, derived from the payload that
    will actually be pushed.

    The link is built from the SAME rows the website seals, so it can only
    ever point at the key the record really carries. Guessing a key would
    produce a 404, and a broken proof link is worse than no link at all —
    which is why the message path refused to mint links until the payload
    could be built first.
    """
    from urllib.parse import quote
    site = site_url()
    out: dict = {}
    for row in _scan_signal_rows(payload):
        key = str(row.get("signal_key") or "")
        if not key:
            continue
        out[(row["symbol"], row["direction"])] = f"{site}/call/{quote(key, safe='')}"
    return out


def caller_fills_on_paper(engine, caller: str) -> bool:
    """True only when this caller's confirm is KNOWN to be a paper one.

    A bot that is not live fills everyone on paper; on a live bot a caller
    whose confirm is a practice one does (`confirm_is_practice`). Anything
    that cannot be read is answered False, which holds the row to the house
    gate's floor."""
    try:
        from bot.config import CONFIG
        if not CONFIG.is_live():
            return True
        fn = getattr(engine, "confirm_is_practice", None)
        return bool(fn(caller)) if callable(fn) else False
    except Exception:  # noqa: BLE001 -- unknown is not "paper"
        return False


def scan_row_idea(r: dict, *, paper: bool = False) -> tuple[Optional[TradeIdea], str]:
    """The trade a scan card row SHOWS, or ``(None, why)`` when it cannot be one.

    THE ✅ PLACED A TRADE THE CARD NEVER SHOWED. The row prints a pullback
    entry, a stop and a target (`row_levels`), and `_build_scan_payload`
    seals those same levels as the provable call; the button carried only the
    symbol, the side and the scan price, and built a MARKET order there with
    a flat 3% stop and 6% target. So the idea is built here, from the row's
    own levels, and the button names it by id.

    ``paper`` says the caller's confirm is known to be a paper one. The floor
    asked is then the one the paper gate applies to a scan card
    (`bot/risk/scan_gate_scope.py`: the strategy-type floor, asked once);
    otherwise the house gate's.

    A LIMIT, because the entry the card prints is a pullback away from the
    price: a market order fills at the price, which is a different entry. The
    confidence is the row's own SCORE, the figure the card prints beside it --
    the scanner's measurement of this row, and not the flat 0.6 the old
    button stamped on every row, which cleared the 0.60 confidence floor by
    construction. A row whose score does not clear the floor the risk gate
    applies (`clears_confidence_floor`, the gate's own reading) is not offered,
    because its button's only possible answer is that refusal.
    """
    from bot.risk.confidence_floor import clears_confidence_floor, min_confidence_for
    from bot.risk.quality_ladder import confidence_on_record
    from bot.risk.scan_gate_scope import clears_scan_floor, scan_floor_for

    score = confidence_on_record(r.get("score"))
    if score is None:
        return None, "its scan score could not be read"
    # What the levels are, in the row's own words when it carries them
    # (`_scan_batch` writes `levels_words`); the reasoning names no ATR
    # multiple of its own, because the levels are no longer one.
    how = str(r.get("levels_words") or "stop and target as the card shows them")
    # The scan's own 4h trend, for the paper gate's alignment reading. A tag
    # the house gate does not parse (it reads `htf_trend` and "MTF:" tags), so
    # a live evaluation of this idea reads exactly what it read before.
    trend = row_trend(r)
    try:
        idea = TradeIdea(
            asset=r["sym"], direction=Direction(r["dir"]),
            entry_price=r["entry"], stop_loss=r["sl"], take_profit=r["tp"],
            confidence=score, order_type="limit", source="scan_skill",
            signals_used=[f"SCAN_TREND_4H={trend}"] if trend else [],
            reasoning=(f"Scan card setup for {r['sym']}: pullback limit entry, "
                       f"{how}; scan score {score:.0%}"))
    except (KeyError, TypeError, ValueError):
        return None, "its levels do not make a valid trade"
    cleared = clears_scan_floor(idea) if paper else clears_confidence_floor(idea)
    if not cleared:
        floor = scan_floor_for(idea) if paper else min_confidence_for(idea)
        return None, (f"score {score:.0%} is under the "
                      f"{floor:.0%} confidence floor the "
                      f"risk gate applies")
    return idea, ""


def register_scan_offers(engine, top_setups: list[dict], *, paper: bool = False) -> None:
    """Put each row's own idea in the pending book, as the caller's.

    A PERSON's idea, like `/analyze`'s: written straight into
    ``_pending_ideas`` and never through ``_register_engine_idea``, so the
    autonomous auto-confirm, which reads ownership first, never executes it.
    Each row gets ``idea_id``, or None with ``no_offer`` saying why.
    """
    book = getattr(engine, "_pending_ideas", None)
    atrs = getattr(engine, "_pending_atr", None)
    for r in top_setups:
        idea, why = scan_row_idea(r, paper=paper)
        if idea is None or not isinstance(book, dict):
            r["idea_id"] = None
            r["no_offer"] = why or "the pending-idea book could not be reached"
            continue
        book[idea.id] = idea
        atr = _num(r.get("atr"))
        if isinstance(atrs, dict) and atr is not None and atr > 0:
            # The ATR the card's levels were placed off, for the risk gate's
            # re-check at the tap.
            atrs[idea.id] = atr
        r["idea_id"] = idea.id


def scan_action_rows(top_setups: list[dict], gate: dict,
                     owner: str = "") -> tuple[str, list]:
    """The scan card's actions: ``(header, rows)``, each row a list of
    ``(label, callback_data)``.

    On 2026-09-25 this card offered "Actions — tap to execute" with a ✅ per
    setup while the live-performance governor was refusing every entry, so the
    tap was answered "Risk: REJECTED" and nothing else could have happened.
    The buttons are offered only when the caller's entry gate (`entry_gate`,
    the one reading every status surface asks) is not BLOCKED; when it is,
    the header is the gate's own sentence and there are no buttons. An
    UNREAD gate still offers them: the risk gate decides at the tap, and a
    status that could not be read is not a refusal.

    Each button names the row's registered idea (`register_scan_offers`) and
    carries its owner, the shape every other trade button has, so the tap goes
    through the one ``confirm:`` door: its owner check, its H-18 live
    permission and its drift re-offer. A row with no idea gets no button, and
    the header says why.
    """
    import html as _html

    from bot.core.trade_gate import gate_sentence

    if gate.get("blocked"):
        return ("⛔ <b>No actions</b> — " + _html.escape(gate_sentence(gate))
                + " Nothing on this card can be placed until that changes.", [])
    rows = []
    not_offered = []
    for r in top_setups:
        sym_short = r["sym"].replace("/USDT", "")
        iid = r.get("idea_id")
        if not iid:
            not_offered.append(
                f"{sym_short}: {r.get('no_offer') or 'no trade was built from this row'}")
            continue
        rows.append([
            (f"✅ {sym_short}", f"confirm:{iid}:{owner}"),
            ("Limit", f"setlimit:{iid}:{owner}"),
            ("Skip", f"reject:{iid}:{owner}"),
        ])
    note = ("\n<i>Not offered: " + _html.escape("; ".join(not_offered)) + ".</i>"
            if not_offered else "")
    if not rows:
        return "⛔ <b>No actions</b>" + note, []
    return ("⚔️ <b>Actions</b> — tap to execute\n"
            "<i>✅ places the entry shown, as a limit order, with its stop "
            "and target.</i>" + note), rows


def _push_scan_to_dashboard(results: list[dict], engine=None, payload: dict | None = None) -> None:
    """Push the scan payload to the website (scan + signal stream).

    `payload` lets a caller that already built one (to render verify links in
    the Telegram message) push the SAME object — rebuilding it here would
    stamp a fresh timestamp and mint different keys, so every link in the
    message would 404.
    """
    try:
        from bot.core.signal_outcomes import publish_signals
        from bot.utils.website_sync import sync_scan_in_background
        if payload is None:
            payload = _build_scan_payload(results, engine)
        sync_scan_in_background(payload)
        # Also append the scan's signals to the global signal-stream (every
        # generated signal, taken or not). Best-effort, non-blocking; recorded
        # too, so the engine can say later what became of each one.
        publish_signals(_scan_signal_rows(payload))
    except Exception as exc:
        log.warning("Dashboard scan push failed: %s", exc)


async def _push_scan(results: list[dict], engine=None, payload: dict | None = None) -> None:
    """`_push_scan_to_dashboard`, with the 4h trend the board's LONG trend
    gate asks about read first (`board_trend_gate.prepare`).

    The gate is off by default, and then this is the push and nothing else:
    no payload is built here and no candle is read. On, the payload is built
    here when the caller has none, so the push sends the object whose rows
    the trend was read for. A failure to read is logged and the push goes
    ahead; the gate publishes a LONG whose trend it could not read.
    """
    from bot.core import board_trend_gate
    if board_trend_gate.gate_on():
        try:
            if payload is None:
                payload = _build_scan_payload(results, engine)
            await board_trend_gate.prepare(engine, _scan_signal_rows(payload))
        except Exception as exc:  # noqa: BLE001 -- the push decides, and says, on its own
            log.warning("Board trend read before the scan push skipped: %s",
                        type(exc).__name__)
    _push_scan_to_dashboard(results, engine, payload=payload)


# ── Symbol universe ────────────────────────────────────────────────
# No count in this banner on purpose. The bridge's twin of this list once
# said 66 while holding 70; prose counts drift the first time a symbol is
# added. Everything user-facing derives from len(UNIVERSE).
_SYMS = (
    "BTC ETH SOL TON XRP DOGE BNB SUI ADA LINK BCH AVAX DOT ICP NEAR "
    "LTC AAVE UNI OP WLD WIF ORDI ARB TRX XLM ETC APT HBAR BONK PENDLE "
    "XMR ALGO CRV TIA RENDER INJ JUP FET APE SEI ATOM LDO FIL ENA ONDO "
    "TAO HYPE JTO DYDX DASH ZEC LAB VIRTUAL PUMP FARTCOIN TRUMP BIO M "
    "CHIP B ASTER SIREN SKYAI PENGU WLFI RAVE XPL"
)
UNIVERSE = [f"{s}/USDT" for s in _SYMS.split()]


# ── Helpers ────────────────────────────────────────────────────────

# RSI and ATR imported from bot.formatters.rich_cards


def live_scan_title(now_str: str) -> str:
    """The title of the confluence scan, with the strategy's name under it.

    `/v21` and the v2.1 flip alerts speak in the same chat as this scan. It is
    the confluence one, and says so wherever its title is printed: on the text
    reply and on the caption of the card image, which is sent instead of it.
    """
    return (f"\u2694\ufe0f <b>RUNECLAW Live Scan</b> — {now_str}\n"
            f"<i>{CONFLUENCE_LABEL}</i>")


def _dir_emoji(d: str) -> str:
    return "\U0001f7e2" if d == "LONG" else "\U0001f534"

_BARS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"

def _score_bar(score: float) -> str:
    return _BARS[min(int(score * len(_BARS)), len(_BARS) - 1)] * 4


async def _scan_symbol(exchange, symbol: str, analyzer=None) -> Optional[dict]:
    """Fetch OHLCV and compute scan metrics for one symbol.

    When ``analyzer`` is supplied and CONFIG enables it, direction + score come
    from the REAL trade-deciding engine (Analyzer.scan_read: same indicators,
    regime, confluence electorate and rule-based thesis) so the scan card no
    longer contradicts the per-asset analysis. The lightweight momentum
    heuristic below remains the fail-safe fallback.
    """
    try:
        ohlcv = await exchange.fetch_ohlcv(symbol, "4h", limit=100)
    except Exception:
        return None
    # The MARK is read BEFORE the drop and the window AFTER it, because they
    # want different bars. A forming candle's close IS the current price, so
    # dropping it from `price` would answer with a close up to four hours old;
    # keeping it in the window made every measurement below repaint, and
    # `vol_ratio` worst of all — `v[-1]` is a part-period's volume charged
    # against a 20-bar mean of whole ones, so a fresh 4h bar read ~0.25x on the
    # one figure that is supposed to detect a volume SPIKE.
    mark = price_on_record(ohlcv[-1][4]) if ohlcv and len(ohlcv[-1]) > 4 else None
    ohlcv = drop_forming_candle(ohlcv, "4h")
    if not ohlcv or len(ohlcv) < 30:
        return None
    # A CLOSED bar with a price the venue did not state makes the series
    # missing, not neutral. `np.array` turns the null into NaN silently and
    # `price > sma50` is False, so the heuristic below read a clean uptrend
    # with one null close as SHORT 0.5, over the 0.4 setup gate, while the
    # engine read it could not make fell back to that heuristic unseen.
    # `Analyzer.analyze` refuses the same series (`ohlc_on_record`).
    if not ohlc_on_record(ohlcv):
        return None
    o = np.array([c[1] for c in ohlcv], dtype=float)
    h = np.array([c[2] for c in ohlcv], dtype=float)
    l = np.array([c[3] for c in ohlcv], dtype=float)
    c = np.array([c[4] for c in ohlcv], dtype=float)
    v = np.array([c[5] for c in ohlcv], dtype=float)
    price = mark if mark is not None else float(c[-1])
    rsi, atr = _compute_rsi(c), _compute_atr(h, l, c)
    vm = float(np.mean(v[-20:])) if len(v) >= 20 else float(np.mean(v))
    vol_ratio = float(v[-1] / vm) if vm > 0 else 1.0
    sma20 = float(np.mean(c[-20:])) if len(c) >= 20 else price
    sma50 = float(np.mean(c[-50:])) if len(c) >= 50 else sma20
    # Heuristic direction/score — the fail-safe fallback.
    if rsi < 40 and price < sma20:       direction = "SHORT"
    elif rsi > 60 and price > sma20:     direction = "LONG"
    elif price > sma50:                  direction = "LONG"
    else:                                direction = "SHORT"
    mom = abs(rsi - 50.0) / 50.0
    trend_s = min(abs(price - sma50) / sma50 * 10, 1.0) if sma50 > 0 else 0
    score = round(mom * 0.4 + trend_s * 0.3 + min(vol_ratio / 3, 1.0) * 0.3, 3)
    engine_dir = None
    # Which path scored this row, and why the heuristic did when it did. Said
    # on the row and counted (`SCORING_TALLY`): a fallback used to be silent,
    # so a scan scored by the heuristic read exactly like one the engine made.
    scored_by = SCORED_FALLBACK
    fallback_reason: Optional[str] = FALLBACK_NO_ANALYZER
    # ── Unify with the real analyzer (default ON) ──────────────────────
    from bot.config import CONFIG
    if analyzer is not None and not getattr(CONFIG.analyzer, "scan_use_analyzer_engine", True):
        fallback_reason = FALLBACK_ANALYZER_OFF
    elif analyzer is not None:
        try:
            change_now = (((price - float(c[-7])) / float(c[-7])) * 100.0
                          if len(c) >= 7 and c[-7] > 0 else 0.0)
            sig = MarketSignal(
                symbol=symbol, price=price, change_pct_24h=round(change_now, 2),
                volume_usd_24h=float(price * v[-1]) if v[-1] > 0 else 0.0,
                timestamp=datetime.now(UTC))
            read = await analyzer.scan_read(sig, ohlcv)
            if read and read.get("direction"):
                direction = read["direction"]
                score = round(float(read.get("score", score)), 3)
                engine_dir = read.get("regime")
                scored_by, fallback_reason = SCORED_ANALYZER, None
            else:
                fallback_reason = FALLBACK_NO_DIRECTION
        except Exception as exc:  # noqa: BLE001 -- the heuristic scores it, said below
            fallback_reason = FALLBACK_ANALYZER_RAISED
            # The class, never the message: an exception's text can carry a
            # venue's response, and this line reaches a log.
            log.debug("scan_read raised for %s: %s", symbol, type(exc).__name__)
    SCORING_TALLY[scored_by] += 1
    if fallback_reason is not None:
        SCORING_TALLY[f"{SCORED_FALLBACK}:{fallback_reason}"] += 1
    log.debug("scan row %s scored by %s%s", symbol, scored_by,
              f" ({fallback_reason})" if fallback_reason else "")
    patterns = scan_all_chart_patterns(o, h, l, c, volumes=v)
    # 24h change (~6 bars of 4h) for the scan display. The formatters already
    # read "change_pct"; without this it was always 0 → the %-change was never
    # shown (deep-audit low: dead change_str).
    change_pct = (((price - float(c[-7])) / float(c[-7])) * 100.0
                  if len(c) >= 7 and c[-7] > 0 else 0.0)
    return {"sym": symbol, "price": price, "dir": direction, "score": score,
            "rsi": round(rsi, 1), "atr": round(atr, 4),
            "vol_ratio": round(vol_ratio, 2), "sma20": round(sma20, 4),
            # None with fewer than fifty closed bars: `sma50` above falls back
            # to the SMA20 for the heuristic, which is not a fifty-bar reading.
            "sma50": round(sma50, 4) if len(c) >= 50 else None,
            "change_pct": round(change_pct, 2), "regime": engine_dir,
            "scored_by": scored_by, "fallback_reason": fallback_reason,
            "patterns": patterns,
            # The closed bars the card's swing stop and structure target are
            # read from (`row_levels`). Tuples: the row is copied shallowly
            # for each caller. Never sent to the website.
            "bar_highs": tuple(float(x) for x in h),
            "bar_lows": tuple(float(x) for x in l)}


# ── Formatters ─────────────────────────────────────────────────────

def _fmt_quick(r: dict) -> str:
    s = r["sym"].replace("/USDT", "")
    change = r.get("change_pct", 0)
    change_str = f" | {'+' if change >= 0 else ''}{change:.1f}%" if change else ""
    return (f"{_dir_emoji(r['dir'])} <b>{s}</b>  ${r['price']:,.4g}{change_str}  "
            f"RSI {r['rsi']}  Vol {r['vol_ratio']}x  {_score_bar(r['score'])} {r['score']:.0%}")

def _fmt_detail(r: dict) -> str:
    s = r["sym"].replace("/USDT", "")
    change = r.get("change_pct", 0)
    change_str = f" | {'+' if change >= 0 else ''}{change:.1f}%" if change else ""
    lines = [f"{_dir_emoji(r['dir'])} <b>{s}/USDT</b> \u2014 {r['dir']}{change_str}",
             f"  Price <code>${r['price']:,.6g}</code>  RSI <code>{r['rsi']}</code>  ATR <code>{r['atr']:.4g}</code>",
             f"  Vol <code>{r['vol_ratio']}x</code>  SMA20 <code>${r['sma20']:,.6g}</code>",
             f"  Score {_score_bar(r['score'])} <b>{r['score']:.0%}</b>"]
    if r.get("patterns"):
        pats = ", ".join(f"{p['name']} ({p['signal']}, {pattern_score_text(p.get('confidence'))})"
                         for p in r["patterns"][:3])
        lines.append(f"  Patterns: {pats}")
    return "\n".join(lines)


# ── Core command handler ───────────────────────────────────────────

async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /scan [mode|symbol]."""
    engine = context.bot_data.get("engine")
    if engine is None:
        await update.message.reply_text("Engine not initialized.")
        return

    args = (context.args or [])
    mode = args[0].lower() if args else "quick"

    # Single symbol mode
    if mode.upper() + "/USDT" in UNIVERSE or mode.upper().endswith("/USDT"):
        sym = mode.upper() if "/" in mode else mode.upper() + "/USDT"
        await _scan_single(update, context, engine, sym)
        return

    if mode == "quick":
        await _scan_batch(update, context, engine, top_n=10, patterns=False, ai=False)
    elif mode == "deep":
        await _scan_batch(update, context, engine, top_n=len(UNIVERSE),
                          patterns=False, ai=False)
    elif mode == "deepall":
        await _scan_batch(update, context, engine, top_n=len(UNIVERSE),
                          patterns=True, ai=True)
    elif mode == "swing":
        await _scan_filtered(update, context, engine, filter_type="swing")
    elif mode == "scalp":
        await _scan_filtered(update, context, engine, filter_type="scalp")
    else:
        await update.message.reply_text(
            "<b>Usage:</b>\n"
            "/scan — quick top 10\n"
            f"/scan deep — full {len(UNIVERSE)} symbols\n"
            "/scan deepall — full + patterns + AI\n"
            "/scan swing — swing filter\n"
            "/scan scalp — scalp filter\n"
            "/scan BTC — single symbol",
            parse_mode="HTML",
        )


async def _fullscan_rows(engine):
    """The universe read every scan pass shares: ``(rows, shared)``.

    ``rows`` are copies (callers annotate them in place: entry, stop,
    target); a symbol the exchange would not serve is ``None``. ``shared`` is
    the flight, for its note on a reused read.
    """
    exchange = await engine.scanner._get_exchange()
    _analyzer = getattr(engine, "analyzer", None)
    # ONE MARKET READ FOR EVERYONE WHO ASKS TOGETHER, AND A BOUNDED ONE. The
    # per-symbol read is the same for every caller (4h bars and the rule
    # engine, no person in it), and it was an unbounded gather of the whole
    # universe per call, so a group asking together fired 67 requests each at
    # once. It is now shared (`bot/core/scan_flight.py`) and at most ten
    # symbols are in flight. Everything after it (the entry gate, the offers,
    # the buttons) is still this caller's own.
    from bot.core.scan_flight import FLIGHTS, FULLSCAN_TTL_S

    async def _read():
        _sem = asyncio.Semaphore(10)

        async def _one(sym):
            async with _sem:
                return await _scan_symbol(exchange, sym, _analyzer)
        rows = await asyncio.gather(*[_one(sym) for sym in UNIVERSE])
        # Which path scored this read, once per read (M5); each row says too.
        _by = scoring_counts([r for r in rows if r])
        log.info("fullscan read %d of %d symbols: %d scored by the analyzer, "
                 "%d by the fallback", sum(1 for r in rows if r), len(UNIVERSE),
                 _by[SCORED_ANALYZER], _by[SCORED_FALLBACK])
        return rows

    _shared = await FLIGHTS.run(("fullscan", id(engine)), _read,
                                ttl_s=FULLSCAN_TTL_S, keep=lambda rows: any(rows))
    # Copies: the rows below are annotated in place (entry, stop, target).
    return [dict(r) if r else r for r in _shared.value], _shared


async def website_scan(engine, top_n: int = 10) -> Optional[int]:
    """The quick /scan pass, run for the website alone: no chat, no buttons.

    The website's setup cards and its signal stream were filled only by a
    person running /scan; the engine's own cycle pushes a summary and no
    cards, so with nobody scanning both went hours stale while the heartbeat
    stayed fresh (2026-10-18). The engine's refresher
    (`bot/core/website_refresh.py`) calls this on a cadence: the same read
    (one shared flight), the same payload, the same push as /scan quick.

    Returns how many markets were read, or None when none was: then nothing
    is pushed, because an absence must not replace the last measurement.
    """
    raw, _shared = await _fullscan_rows(engine)
    readable = sorted((r for r in raw if r), key=lambda x: x["score"], reverse=True)
    if not readable:
        return None
    payload = _build_scan_payload(readable[:top_n], engine)
    await _push_scan(readable, engine, payload=payload)
    return len(readable)


async def _scan_batch(update: Update, context: ContextTypes.DEFAULT_TYPE,
                      engine, top_n: int, patterns: bool, ai: bool) -> None:
    msg = await update.message.reply_text("\u23f3 Scanning market...")
    from bot.core.scan_flight import FULLSCAN_TTL_S, shared_note
    raw, _shared = await _fullscan_rows(engine)
    _shared_line = shared_note(_shared, FULLSCAN_TTL_S)
    # How much of the universe actually answered. The list comprehension below
    # deletes every symbol the exchange would not serve, and without this count
    # a pass that read half the universe renders exactly like a whole one.
    _readable = sum(1 for r in raw if r)
    results = sorted((r for r in raw if r), key=lambda x: x["score"], reverse=True)[:top_n]
    if not results:
        await msg.edit_text(unreadable_verdict("Scan", len(UNIVERSE)),
                            parse_mode="HTML")
        return

    # ── BTC Gate Check ──
    btc_gate = ""
    btc_r = next((r for r in raw if r and r["sym"] == "BTC/USDT"), None)
    if btc_r:
        btc_price = btc_r["price"]
        btc_vwap = btc_r["sma20"]  # Use SMA20 as VWAP proxy
        btc_rsi = btc_r["rsi"]
        btc_vs_vwap = (btc_price - btc_vwap) / btc_vwap * 100 if btc_vwap > 0 else 0
        gate_icon = "\u2705" if btc_vs_vwap > -0.5 else "\u26a0\ufe0f" if btc_vs_vwap > -2 else "\u274c"
        gate_label = "OPEN" if btc_vs_vwap > -0.5 else "CAUTION" if btc_vs_vwap > -2 else "CLOSED"
        btc_gate = (
            f"<b>BTC GATE</b>  {gate_icon} {gate_label}\n"
            f"Price <code>${btc_price:,.0f}</code>  |  SMA20 <code>${btc_vwap:,.0f}</code>  "
            f"({'+' if btc_vs_vwap >= 0 else ''}{btc_vs_vwap:.1f}%)  RSI {btc_rsi}\n"
            f"{'━' * 28}\n"
        )

    # ── Summary header ──
    now_str = datetime.now(UTC).strftime('%H:%M UTC')
    header = f"{live_scan_title(now_str)}\n{'━' * 28}\n"
    header += btc_gate

    # ── Top setups with details ──
    from bot.config import CONFIG
    leverage = CONFIG.exchange.default_leverage
    # The floor the website's cards use, then the same filters, then at most
    # `max_same_direction` a side (V4), then six.
    _above = [r for r in results if r["score"] >= SETUP_SCORE_FLOOR]
    _eligible, _filtered = split_setups(_above)
    _eligible, _side_capped = cap_same_direction(_eligible)
    top_setups = _eligible[:6]  # Max 6 setups
    # Build the website payload NOW, before the message is rendered, so each
    # setup can carry the REAL verify key the record will be sealed under.
    # The same object is pushed below — rebuilding would restamp the scan
    # instant and every link would point at a key that never existed.
    try:
        _scan_payload = _build_scan_payload(results, engine)
        _verify = _scan_verify_links(_scan_payload)
    except Exception as exc:            # links are a bonus; never break a scan
        log.warning("verify-link build failed: %s", exc)
        _scan_payload, _verify = None, {}
    skipped = [r for r in results if r["score"] < SETUP_SCORE_FLOOR]

    # A SETUP WITHOUT A SIDE IS NOT A SETUP. Entry, stop and target are all
    # placed relative to a direction, so a row whose direction could not be
    # determined has no levels to carry — and the old `else` arm gave it SHORT
    # ones, putting the stop above the price and the targets below it.
    #
    # Dropped rather than left levelless, because the renderer below reads
    # `entry`/`sl`/`tp` unguarded and `abs(None - None)` is a crash, not a
    # blank. Dropped is not the same as hidden: the count is disclosed under
    # the card, next to the coverage note, for the reason scan_coverage.py
    # already gives — a bounded list published without saying what it dropped
    # reads as the whole.
    _no_direction = [r for r in top_setups if r["dir"] not in ("LONG", "SHORT")]
    top_setups = [r for r in top_setups if r["dir"] in ("LONG", "SHORT")]

    # Entry, stop and target for each setup: `row_levels`, the reading the
    # website's card is built from. A row it cannot place (an ATR that did
    # not read) is dropped and counted, as a row with no side is.
    _no_levels = []
    _placed = []
    for r in top_setups:
        lv = row_levels(r)
        if lv is None:
            _no_levels.append(r)
            continue
        r["entry"], r["sl"], r["tp"] = lv.entry, lv.stop, lv.tp1
        r["rr"] = lv.rr
        r["sl_basis"], r["tp_basis"] = lv.sl_basis, lv.tp_basis
        r["tp1_past_extreme"] = lv.tp1_past_extreme
        r["levels_words"] = f"{stop_words(lv)}, {target_words(lv)}"
        # A pullback limit: the fee reading prices its entry at the maker rate.
        r["order_type"] = "limit"
        _placed.append(r)
    top_setups = _placed

    # ── Render scan results card image ──
    card_sent = False
    try:
        from bot.formatters.signal_card import render_scan_results_card
        btc_gate_data = None
        if btc_r:
            btc_vs = (btc_r["price"] - btc_r["sma20"]) / btc_r["sma20"] * 100 if btc_r["sma20"] > 0 else 0
            btc_gate_data = {
                "price": btc_r["price"],
                "sma20": btc_r["sma20"],
                "rsi": btc_r["rsi"],
                "vs_vwap": btc_vs,
                "label": "OPEN" if btc_vs > -0.5 else "CAUTION" if btc_vs > -2 else "CLOSED",
            }
        card_png = render_scan_results_card(
            top_setups, btc_gate=btc_gate_data,
            scan_label="LIVE SCAN", timestamp=now_str,
            setup_floor=SETUP_SCORE_FLOOR)
        if card_png:
            import io as _io
            buf = _io.BytesIO(card_png)
            buf.name = "scan.png"
            chat_id = update.effective_chat.id if update.effective_chat else None
            if chat_id:
                # The caption carries the coverage disclosure too: when the
                # card renders, `body` is never sent, so a note that lives
                # only on the fallback path never appears on the surface
                # people actually screenshot.
                await context.bot.send_photo(
                    chat_id=chat_id, photo=buf,
                    caption=(live_scan_title(now_str)
                             + coverage_note(len(UNIVERSE), _readable) + no_direction_note(_no_direction)
                             + direction_cap_note(_side_capped)
                             + (f"\n<i>{_shared_line}</i>" if _shared_line else "")),
                    parse_mode="HTML")
                card_sent = True
    except Exception as exc:
        log.warning("Scan card render failed: %s", exc, exc_info=True)

    # Group setups by asset category (shared helper) with a header per category
    # so /fullscan reads grouped (Crypto, Metal, Stock, …) like every other
    # scan command. Global numbering is preserved across groups.
    from bot.core.market_scanner import (
        group_by_category, category_icon, category_for_symbol,
    )
    top_setups = [r for _grp in
                  group_by_category(top_setups, lambda x: category_for_symbol(x["sym"])).values()
                  for r in _grp]
    setup_lines = []
    _last_cat = None
    for i, r in enumerate(top_setups, 1):
        _cat = category_for_symbol(r["sym"])
        if _cat != _last_cat:
            setup_lines.append(f"{category_icon(_cat)} <b>{_cat}</b>")
            _last_cat = _cat
        sym = r["sym"].replace("/USDT", "")
        entry = r["entry"]
        sl = r["sl"]
        tp = r["tp"]
        direction = r["dir"]
        # Gross and after fees, at the maker rate this resting limit pays.
        from bot.core.trade_costs import net_reward_risk, rr_words
        rr_text = rr_words(net_reward_risk(entry, sl, tp, order_type="limit"),
                           suffix=":1", wrap=lambda s: f"<code>{s}</code>")
        sl_dist = abs(entry - sl) / entry * 100 if entry > 0 else 0
        tp_dist = abs(tp - entry) / entry * 100 if entry > 0 else 0

        # The mark off the card floor (`score_status`): every row listed here
        # cleared it, and it used to print \u274c under 60.
        score_pct = int(r["score"] * 100)
        score_icon = score_status(r["score"]).mark
        # A first target past the bars it reads: said, never refused (M6).
        _past = ""
        if r.get("tp1_past_extreme") is True:
            _past = (f"\n  <i>TP is past the {int(CONFIG.scan.tp_structure_bars)}-bar "
                     f"{'high' if direction == 'LONG' else 'low'}</i>")

        setup_lines.append(
            f"<b>#{i} — {sym}USDT</b>  {_dir_emoji(direction)} {direction}\n"
            f"  Entry: <code>${entry:,.6g}</code>  (limit, on a pullback)\n"
            f"  TP:    <code>${tp:,.6g}</code>  (+{tp_dist:.1f}%, +{float(r['rr']):.2f}R)\n"
            f"  SL:    <code>${sl:,.6g}</code>  (-{sl_dist:.1f}%, -1.0R, "
            f"{'swing' if r.get('sl_basis') == 'swing' else 'capped'})\n"
            f"  R:R:   {rr_text}  |  RSI {r['rsi']}  |  Vol {r['vol_ratio']}x\n"
            f"  Score: {score_icon} {score_pct}/100" + _past
            + (f"\n  \U0001f512 <a href=\"{_verify[(sym, direction)]}\">verify this call</a>"
               if (sym, direction) in _verify else "")
        )

    body = "\n\n".join(setup_lines) if setup_lines else "No setups above threshold."
    if setup_lines:
        # The one leverage the scan states, the configured default; R does
        # not move with it, so the targets and the stop are in R.
        body += (f"\n\n<i>Leverage: {float(leverage):g}x (the configured default). "
                 "Targets and the stop are in R, the stop's distance.</i>")

    if skipped:
        body += f"\n\n<i>{len(skipped)} symbols below gate threshold</i>"
    # What the filters and an unreadable ATR dropped: counted, not hidden.
    body += filter_note(_filtered)
    body += direction_cap_note(_side_capped)
    body += scoring_note(scoring_counts(results))
    if _no_levels:
        body += (f"\n\n<i>{len(_no_levels)} setup(s) not shown: no volatility "
                 f"reading to place their levels from.</i>")

    # "Below threshold" and "never read" are different facts. The line above
    # only ever counted the first one, so a pass that lost 40 symbols to the
    # exchange looked like a pass where 40 symbols simply scored badly.
    body += coverage_note(len(UNIVERSE), _readable) + no_direction_note(_no_direction)
    if _shared_line:
        body += f"\n\n<i>{_shared_line}</i>"

    # Provable Calls, where screenshots are born: every setup above is sealed
    # (sha256 over its decision facts) the moment it reaches the platform, so a
    # forwarded screenshot of this message can be checked against the record
    # instead of trusted. No per-call link here on purpose — this message is
    # rendered BEFORE the stream push assigns keys, and a link that 404s would
    # be worse than none.
    if setup_lines:
        _site = site_url()
        body += (f"\n\n\U0001f512 <i>Every call above is sealed when it is made — "
                 f"verify any of them at <a href=\"{_site}/dashboard#signals\">the signal "
                 f"stream</a>, or read how at <a href=\"{_site}/provable\">/provable</a>.</i>")

    text = header + "\n" + body

    if ai and results and not card_sent:
        text += "\n\n\u23f3 <i>Generating AI summary...</i>"
        await msg.edit_text(text, parse_mode="HTML")
        summary = await _ai_summary(results[:15])
        text = text.replace("\u23f3 <i>Generating AI summary...</i>",
                            f"\U0001f916 <b>AI Summary:</b>\n{summary}")

    # ── Build per-setup action buttons (max 6 rows) ──
    # Asked of the caller's own entry gate first: a button whose only possible
    # answer is a refusal is a door painted on a wall (scan_action_rows).
    from bot.core.trade_gate import entry_gate
    _caller = str(update.effective_user.id) if update.effective_user else ""
    _gate = entry_gate(engine, _caller)
    if not _gate.get("blocked"):
        # Each row's OWN trade, registered as the caller's before its button
        # is built: the button names it by id (scan_row_idea).
        # Which floor a row is offered against: the paper gate's for a
        # caller whose confirm is known to be paper, the house's otherwise.
        register_scan_offers(engine, top_setups,
                             paper=caller_fills_on_paper(engine, _caller))
    btn_text, rows = scan_action_rows(top_setups, _gate, _caller)
    buttons = [[InlineKeyboardButton(label, callback_data=data) for label, data in row]
               for row in rows]
    if buttons:
        # The caller's own record in each class the offered rows belong to
        # (`class_lines_for`), in the text that reaches them on both paths:
        # one line per class, since the record is the class's, not the row's.
        import html as _html

        from bot.formatters.idea_context import class_lines_for
        _offered = [r["sym"] for r in top_setups if r.get("idea_id")]
        for _line in class_lines_for(engine, _caller, _offered):
            btn_text += f"\n{_html.escape(_line)}"

    kb = InlineKeyboardMarkup(buttons) if buttons else None

    if card_sent:
        # Card image already sent — delete the "Scanning..." message
        # and send buttons as a compact text follow-up
        try:
            await msg.delete()
        except Exception:
            pass
        if ai and results:
            summary = await _ai_summary(results[:15])
            btn_text += f"\n\n\U0001f916 <b>AI:</b> {summary}"
        chat_id = update.effective_chat.id if update.effective_chat else None
        # A refusal is sent although it carries no buttons: it is the reason
        # there are none, and without it the card simply has no actions.
        if chat_id and (kb or top_setups):
            await context.bot.send_message(
                chat_id=chat_id, text=btn_text,
                parse_mode="HTML", reply_markup=kb)
    else:
        # Fallback: plain text with buttons (no Pillow or card failed). The
        # actions line travels whether or not there are buttons: it says what
        # ✅ places and names any row that was not offered.
        if top_setups:
            text += "\n\n" + btn_text
        await msg.edit_text(text, parse_mode="HTML", reply_markup=kb)

    # Push scan data to website dashboard
    all_results = sorted((r for r in raw if r), key=lambda x: x["score"], reverse=True)
    await _push_scan(all_results, engine, payload=_scan_payload)


async def _scan_filtered(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         engine, filter_type: str) -> None:
    msg = await update.message.reply_text(f"\u23f3 Running {filter_type} scan...")
    exchange = await engine.scanner._get_exchange()
    _analyzer = getattr(engine, "analyzer", None)
    raw = await asyncio.gather(*[_scan_symbol(exchange, s, _analyzer) for s in UNIVERSE])
    results = [r for r in raw if r is not None]
    _readable = len(results)
    if filter_type == "swing":
        results = [r for r in results if 30 <= r["rsi"] <= 55 and r["dir"] == "LONG" and r["score"] >= 0.3]
        label = "Swing"
    else:
        results = [r for r in results if r["vol_ratio"] >= 1.5 and r["score"] >= 0.4]
        label = "Scalp"
    results = sorted(results, key=lambda x: x["score"], reverse=True)[:15]
    if not results:
        # "No swing setups found right now" is a claim about the market. When
        # zero symbols were readable it is a claim about the network wearing
        # the market's clothes, and it read identically either way.
        await msg.edit_text(
            empty_result_line(label.lower(), len(UNIVERSE), _readable),
            parse_mode="HTML")
        return
    header = f"\U0001f3af <b>RUNECLAW {label} Scan</b> -- {len(results)} setups\n"
    await msg.edit_text(
        header + "\n" + "\n\n".join(_fmt_detail(r) for r in results)
        + coverage_note(len(UNIVERSE), _readable), parse_mode="HTML")

    # Push all scan results (not just filtered) to dashboard
    all_results = sorted((r for r in raw if r is not None), key=lambda x: x["score"], reverse=True)
    await _push_scan(all_results, engine)


async def _scan_single(update: Update, context: ContextTypes.DEFAULT_TYPE,
                       engine, symbol: str) -> None:
    msg = await update.message.reply_text(f"\u2694\ufe0f <i>Deep scanning {symbol}...</i>", parse_mode="HTML")
    exchange = await engine.scanner._get_exchange()

    # Fetch rich analysis data
    data = await fetch_analysis_data(exchange, symbol, timeframe="1h")
    result = await _scan_symbol(exchange, symbol, getattr(engine, "analyzer", None))

    if data is None and result is None:
        await msg.edit_text(f"Could not fetch data for {symbol}.")
        return

    # Try to generate a trade idea
    idea = None
    try:
        if result:
            signal = MarketSignal(symbol=symbol, price=result["price"],
                                  change_pct_24h=data["change_pct"] if data else None,
                                  volume_usd_24h=data["volume_24h_usd"] if data else 0.0,
                                  momentum_score=result["score"])
            idea = await engine._analyze_signal(signal, timeframe="1h")
    except Exception as exc:
        log.warning("Engine analysis failed for %s: %s", symbol, exc)

    if data:
        # Rich analysis card
        text = render_analysis_card(data, idea)

        # Add chart patterns if available
        if result and result.get("patterns"):
            text += "\n\n<b>Chart Patterns:</b>\n"
            for p in result["patterns"][:5]:
                text += (f"  \u2022 <b>{p['name']}</b> \u2014 {p['signal']} "
                         f"({pattern_score_text(p.get('confidence'))})\n"
                         f"    <i>{p.get('description','')}</i>\n")

        # Add risk verdict
        if idea and result:
            rc = engine.risk.evaluate(idea, atr=result["atr"])
            ve = "\u2705" if rc.verdict == RiskVerdict.APPROVED else "\u26a0\ufe0f"
            text += f"\n<b>Risk:</b> {ve} {rc.verdict.value} \u2014 <i>{rc.reason}</i>"
    else:
        # Fallback to old format
        text = f"\U0001f50e <b>Deep Scan: {symbol}</b>\n\n" + _fmt_detail(result)
        if result and result["patterns"]:
            text += "\n\n<b>Chart Patterns:</b>\n"
            for p in result["patterns"][:5]:
                text += (f"  \u2022 <b>{p['name']}</b> -- {p['signal']} "
                         f"({pattern_score_text(p.get('confidence'))})\n"
                         f"    <i>{p.get('description','')}</i>\n")

    # THE BUTTON IS THE CARD'S IDEA. The card above prints the 1h analyzer's
    # setup and its risk verdict; the button carried the 4h scan row's side
    # and price instead, so a card reading SHORT placed a LONG, and it was
    # offered when the analyzer produced no idea at all. The idea is
    # registered as the caller's (like /analyze) and the button names it; no
    # idea, no button. And only when the card SHOWS it: without the rich data
    # the fallback card prints the scan row, not the analyzer's setup.
    kb = None
    _book = getattr(engine, "_pending_ideas", None)
    if idea is None:
        text += "\n\n<i>No setup from the analyzer, so there is nothing to place.</i>"
    elif not data:
        text += "\n\n<i>The analyzer's setup could not be shown here, so it is not offered.</i>"
    elif isinstance(_book, dict):
        _book[idea.id] = idea
        _atr = _num(result.get("atr")) if result else None
        _atrs = getattr(engine, "_pending_atr", None)
        if _atr is not None and _atr > 0 and isinstance(_atrs, dict):
            # The ATR the card's risk verdict above was evaluated with.
            _atrs[idea.id] = _atr
        _owner = str(update.effective_user.id) if getattr(update, "effective_user", None) else ""
        # What every card offering an idea carries for the person deciding
        # (`idea_context_lines`), only where the card offers it.
        import html as _html

        from bot.formatters.idea_context import idea_context_lines
        for _line in idea_context_lines(engine, _owner, idea):
            text += f"\n{_html.escape(_line)}"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("\u2705 Confirm", callback_data=f"confirm:{idea.id}:{_owner}"),
            InlineKeyboardButton("\u274c Reject", callback_data=f"reject:{idea.id}:{_owner}"),
        ]])
    await msg.edit_text(text, parse_mode="HTML", reply_markup=kb)


# ── AI summary helper ─────────────────────────────────────────────

async def _ai_summary(results: list[dict]) -> str:
    # Audit fix #24: the old call passed (prompt, tier=..., max_tokens=...) to
    # llm_complete, which takes (client, config, system_prompt, user_prompt) —
    # it raised TypeError on every call and the feature was silently dead.
    try:
        from bot.llm.provider import (
            llm_complete, resolve_tier_config, create_llm_client, LLMTier)
        from bot.config import CONFIG
    except ImportError:
        return "<i>LLM provider unavailable.</i>"
    lines = []
    for r in results:
        pats = ", ".join(p["name"] for p in r.get("patterns", [])[:2]) or "none"
        lines.append(f"{r['sym']}: {r['dir']} score={r['score']:.0%} RSI={r['rsi']} vol={r['vol_ratio']}x pats=[{pats}]")
    system_prompt = ("You are RUNECLAW, a crypto trading analysis assistant. Given scan "
                     "results, write a 2-3 sentence market summary highlighting the "
                     "strongest setups, prevailing bias, and notable patterns. Be "
                     "concise. Never promise or guarantee outcomes.")
    try:
        cfg = resolve_tier_config(LLMTier.SCAN, CONFIG.llm)
        client = create_llm_client(cfg)
        if client is None:
            return "<i>LLM not configured.</i>"
        s = await llm_complete(client, cfg, system_prompt, "\n".join(lines))
        return s.strip() if s else "<i>No summary generated.</i>"
    except Exception as exc:
        log.warning("AI summary failed: %s", exc)
        return "<i>AI summary unavailable.</i>"


# ── Callback handler ──────────────────────────────────────────────

async def callback_confirm_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the ``scan_*`` inline callbacks.

    The scan cards' buttons are ``confirm:`` / ``setlimit:`` / ``reject:`` on
    a registered idea now (`scan_action_rows`, `_scan_single`). What reaches
    here is a ``scan_reject:`` (it places nothing) or a ``scan_confirm:`` /
    ``scan_limit:`` from a card sent before that: those payloads carry a
    symbol, a side and the scan PRICE and nothing else, so the levels the card
    showed are not in them. They used to be placed as a market order at that
    price with a flat 3% stop and 6% target -- a trade the card never showed.
    They are refused, and say so.
    """
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    if data.startswith("scan_reject:"):
        sym = data.split(":")[1]
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(f"\u274c <b>{sym}</b> skipped.", parse_mode="HTML")
        return

    if not (data.startswith("scan_confirm:") or data.startswith("scan_limit:")):
        return
    import html as _html
    sym = data.split(":")[1]
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await query.message.reply_text(
        f"\u26a0\ufe0f <b>{_html.escape(sym)}</b>: this button is from an older "
        "scan card and does not carry the entry, stop and target that card "
        "showed, so nothing was placed. Run the scan again for a card whose "
        "buttons place what it shows.",
        parse_mode="HTML")

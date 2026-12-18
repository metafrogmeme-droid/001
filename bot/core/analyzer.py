"""
RUNECLAW AI Analyzer -- generates trade theses using LLM + technicals.

Upgraded with:
  - Proper MACD signal line (full history EMA, not truncated)
  - True ATR (high-low, high-close, low-close) instead of close-only proxy
  - ADX-14 for trend strength / regime detection
  - VWAP approximation + rolling VWAP (20/50-bar) for institutional bias
  - On-Balance Volume (OBV) with trend detection
  - Fibonacci retracement levels (swing high/low, 23.6%/38.2%/50%/61.8%/78.6%)
  - Candlestick pattern recognition (doji, hammer, engulfing, harami, morning/evening star, etc.)
  - Chart pattern detection (H&S, double top/bottom, flags, triangles, wedges, etc.)
  - Confluence scoring model with chart pattern voter (weighted indicator agreement)
  - Robust LLM response parsing with fallback
  - Source tagging (LLM vs rule-based) on every output
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from bot.compat import UTC
from bot.llm import failure_cause as _fc
from bot.llm.endpoint_health import LLM_HEALTH, EndpointPaused
from bot.llm.usage import cache_kwargs, cache_pair
from bot.risk.quality_ladder import confidence_on_record
from bot.core.cost import (SCOPE_THESIS, CostSummary, budget_bound_for,
                           self_hosted_exemption_on, thesis_dollar_exhausted)
from bot.core.position_telemetry import price_on_record
from bot.core.bar_freshness import bar_freshness_max_periods
from bot.core.signal_path_errors import note_signal_path_error
from bot.utils.candles import bar_freshness_verdict, newest_closed_bar_age, period_end_ms
from bot.core.signal_levels import (atr_on_record, record_atr,
                                     record_idea_levels, record_level)
from typing import TYPE_CHECKING, Mapping, Optional, Sequence

if TYPE_CHECKING:
    from bot.core.why_not import WhyNotLog

# AG-H1: Symbol validation regex — uppercase alphanumeric, optional /pair, optional :settle
# C2-17 FIX: Allow ':' suffix for futures/swap symbols (e.g., XAU/USDT:USDT, NATGAS/USDT:USDT)
_VALID_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,15}(/[A-Z0-9]{1,15}(:[A-Z0-9]{1,15})?)?$")


#: What sent a call to the rule engine, in a person's words.
_RULE_ROUTE_WORDS: dict[str, str] = {
    "RULE_ENGINE": "no LLM is configured",
    "RULE_ENGINE_DECIDES": "the rule engine decides until the LLM is measured",
    "RULE_ENGINE_NO_RECORD": "no recorded thesis for this bar",
    "RULE_ENGINE_BG_THROTTLE": "background scans run on the rule engine",
    "RULE_ENGINE_ADAPTIVE": "the LLM is skipped for a quiet market",
    "RULE_ENGINE_TIER1": "a clear-cut signal is routed to the rules",
    "RULE_ENGINE_BUDGET": "the LLM budget for today is spent",
    "RULE_ENGINE_FALLBACK": "every LLM provider failed",
}


def no_thesis_reason(why: dict) -> tuple[str, str]:
    """``(stage, reason)`` for an analysis that got no thesis, from what
    `_llm_thesis` recorded in ``why``.

    An unreadable model reply is not an ambiguous market: it is a reading
    that did not happen, and its card names the field that failed. A
    neutral rule thesis says which route sent the call to the rules. A None
    nothing explained is said as such, never as either of the two.
    """
    kind = why.get("kind") if isinstance(why, dict) else None
    if kind == "unread":
        field = why.get("field") or "direction"
        what = ("no readable confidence" if field == "confidence"
                else "no LONG or SHORT direction")
        return ("thesis_unread",
                f"The model's reply could not be read ({what}), so no trade "
                "is taken on it")
    if kind == "neutral":
        route = _RULE_ROUTE_WORDS.get(str(why.get("source") or ""), "")
        return ("no_thesis",
                "Ambiguous signal — the rule engine"
                + (f" ({route})" if route else "")
                + " found confluence in the neutral zone and no strong "
                "directional bias from RSI or MACD")
    return ("no_thesis", "No thesis was produced, and nothing recorded why")


def _sanitize_symbol(symbol: str) -> str:
    """Validate and sanitize a trading symbol before use in LLM prompts.

    Raises ValueError if the symbol doesn't match the expected format.
    """
    s = symbol.strip().upper()
    if not _VALID_SYMBOL_RE.match(s):
        raise ValueError(f"Invalid symbol format: {symbol!r}")
    return s

import numpy as np

from bot.config import CONFIG
from bot.core.llm_cache import SemanticLLMCache
from bot.core.ta_utils import Regime, _ema, _compute_adx  # shared TA utils
from bot.core.token_optimizer import (
    AdaptiveFrequency,
    OptimizationStats,
    TieredPipeline,
)
from bot.core.explainability import ExplainabilityEngine
from bot.core.multi_timeframe import MTFConfluence
from bot.core.sentiment import SentimentEngine
from bot.core.smart_money import SmartMoneyEngine
from bot.core.strategy_modes import StrategySelector
from bot.llm.provider import BYOK, LLMProvider, LLMTier, PROVIDER_CATALOG, create_llm_client, fallback_chain, llm_complete, LLMConfig, resolve_tier_config, model_supports_structured_output, model_thinking_always_on, sampling_kwargs as _sampling
from bot.core.volume_profile import compute_volume_profile, poc_magnet_signal
from bot.core.liquidity_sweep import detect_sweeps, sweep_to_confluence_votes
from bot.core.supply_demand import detect_zones, zones_to_confluence
from bot.core.smart_exits import detect_squeeze
from bot.core.chart_patterns import scan_all_chart_patterns
from bot.core.order_flow import OrderFlowAnalyzer, book_imbalance_read
from bot.utils.logger import audit, system_log, trade_log, scan_log
from bot.utils.models import ANALYZER_SOURCE, Direction, MarketSignal, TradeIdea

# Module logger. Several exception handlers below (LLM-calibration writer,
# order-flow / funding / volume-profile / sentiment / supply-demand vote
# guards) call ``logger.*``; without this definition those handlers raised
# NameError and aborted trade-idea generation whenever their inner try block
# threw.
logger = logging.getLogger(__name__)


# ── Advanced Elliott Wave recompute (gated) ──────────────────────
_ELLIOTT_KEYS = ("elliott_impulse", "elliott_corrective", "elliott_diagonal",
                 "elliott_wxy", "elliott_pattern")


# Analyzer schema/version tag stamped into every TradeIdea (audit fix #18).
# Bump when the signal pipeline changes in a way that affects comparability
# of recorded decisions (voters, blending, SL/TP logic).
_ANALYSIS_VERSION = "2026.07-audit25"


# AI-2: the thesis contract enforced via structured outputs on models that
# support output_config.format (Claude 5 family, Opus 4.6+). Only the three
# keys _parse_llm_response actually consumes — a wider schema would just be
# unread tokens. `direction` MUST admit null: the prompt's no-trade contract
# is {"direction": null, ...}, and a LONG/SHORT-only enum would force the
# model to fabricate a direction on every no-setup answer (the exact
# forced-trade failure the schema exists to prevent).
THESIS_JSON_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "direction": {"type": ["string", "null"],
                      "enum": ["LONG", "SHORT", None]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reasoning": {"type": "string"},
    },
    "required": ["direction", "confidence", "reasoning"],
    "additionalProperties": False,
}


# The thesis system prompt for the cheaper scan tier, and for every fallback
# provider. TERSE, NOT LOOSER: that tier's confidence feeds the same blend and
# the same floors as the full one, and its prompt was one sentence, with no
# counter-case, no "cite only what you were given" and no 0.55 no-trade rule.
# It carries those three rules of the full prompt and nothing else of its
# framework, so it stays cheap. "json" stays in it: the OpenAI-compatible
# json_object response format requires the word.
TERSE_THESIS_PROMPT = (
    "You are RUNECLAW, a risk-first crypto analyst. "
    "Return concise analysis in json format with keys: direction, "
    "confidence, reasoning. Rules: cite only indicator values, patterns and "
    "levels given in the data, never invent one; end the reasoning with "
    "\"Against: \" and the single strongest reason the trade fails; if your "
    "confidence is below 0.55, return direction null."
)


def _is_gated_signal_type(signal_type: str, skip_config: str) -> bool:
    """True if ``signal_type`` is in the comma-separated ``SKIP_SIGNAL_TYPES``
    set — an evidence-gated skip for a negative-edge family. Empty config skips
    nothing (trade every family)."""
    if not skip_config:
        return False
    return signal_type in {s.strip() for s in skip_config.split(",") if s.strip()}


def _floor_stop_distance(entry: float, stop_loss: float, direction,
                         min_frac: float) -> float:
    """Widen a too-tight stop to a minimum placeable distance from entry.

    ``|entry - stop_loss|`` is floored to ``min_frac * entry`` (safety —
    prevents an ATR stop that the venue rejects or noise trips instantly).
    Never tightens; a stop already beyond the floor is returned unchanged.
    ``min_frac <= 0`` disables it. See ``AnalyzerConfig.min_stop_distance_pct``.
    """
    if min_frac <= 0 or entry <= 0:
        return stop_loss
    min_dist = min_frac * entry
    if abs(entry - stop_loss) >= min_dist:
        return stop_loss
    return (entry - min_dist) if direction == Direction.LONG else (entry + min_dist)


def _apply_elliott_wave_targets(direction, entry: float, stop_loss: float,
                                take_profit: float, indicators: dict) -> tuple:
    """Wave-anchor the stop and (optionally) extend the target using the
    Elliott impulse's Fibonacci projections. SAFETY: SL is only ever *tightened*
    (moved closer to entry, reducing risk), never loosened; TP is only extended
    further in-favour, never pulled in. Direction must match the impulse signal.
    Returns the (possibly adjusted) ``(stop_loss, take_profit)``. Fail-open.
    """
    from bot.core.elliott import project_targets
    imp = indicators.get("elliott_impulse")
    if not imp:
        return stop_loss, take_profit
    is_long = str(getattr(direction, "value", direction)).upper() == "LONG"
    sig = imp.get("signal")
    if (is_long and sig != "bullish") or (not is_long and sig != "bearish"):
        return stop_loss, take_profit  # impulse disagrees with the trade side
    t = project_targets(imp)
    if not t:
        return stop_loss, take_profit

    inval = t.get("invalidation")
    if inval is not None and inval > 0:
        # Only tighten: for a LONG, a higher invalidation than the ATR stop is
        # tighter (less risk); it must still sit below entry and not hug it.
        if is_long and stop_loss < inval < entry * 0.999:
            stop_loss = float(inval)
        elif (not is_long) and entry * 1.001 < inval < stop_loss:
            stop_loss = float(inval)

    tp2 = t.get("tp2")
    if tp2 is not None and tp2 > 0:
        # Only extend further in-favour than the ATR target.
        if is_long and tp2 > take_profit:
            take_profit = float(tp2)
        elif (not is_long) and tp2 < take_profit:
            take_profit = float(tp2)
    return stop_loss, take_profit


def _run_elliott_detectors(indicators: dict, highs, lows, closes, swings) -> None:
    """Run the 4 Elliott detectors with the given swings and replace the
    elliott_* indicator set. Shared by the ZigZag and timeframe-matched paths.
    """
    from bot.core.chart_patterns import (
        detect_elliott_impulse, detect_elliott_corrective,
        detect_elliott_diagonal, detect_elliott_wxy,
    )
    for k in _ELLIOTT_KEYS:
        indicators.pop(k, None)
    detectors = (
        (detect_elliott_impulse, "elliott_impulse"),
        (detect_elliott_corrective, "elliott_corrective"),
        (detect_elliott_diagonal, "elliott_diagonal"),
        (detect_elliott_wxy, "elliott_wxy"),
    )
    for fn, key in detectors:
        try:
            pat = fn(highs, lows, closes, swings=swings)
        except Exception:
            pat = None
        if pat:
            indicators[key] = pat
            indicators["elliott_pattern"] = pat


def _apply_timeframe_matched_elliott(indicators: dict, strategy_type: str,
                                     mtf_candles: dict) -> None:
    """Recompute the elliott_* indicators on the timeframe whose wave degree
    matches ``strategy_type``. ``mtf_candles`` maps a timeframe string to an
    OHLCV list. No-op (fail-open) when the matched timeframe wasn't supplied or
    the series is too short. Mutates ``indicators``.
    """
    from bot.core.elliott import timeframe_for_strategy, atr_zigzag_pivots
    from bot.core.multi_timeframe import _find_swings

    tf = timeframe_for_strategy(strategy_type)
    series = mtf_candles.get(tf)
    if not series or len(series) < 30:
        return
    arr = np.asarray(series, dtype=float)
    # OHLCV rows: [ts, open, high, low, close, volume]
    highs = arr[:, 2]
    lows = arr[:, 3]
    closes = arr[:, 4]
    if CONFIG.analyzer.elliott_zigzag_enabled:
        swings = atr_zigzag_pivots(highs, lows, closes,
                                   atr_mult=CONFIG.analyzer.elliott_zigzag_atr_mult)
        if not (swings["swing_highs"] or swings["swing_lows"]):
            swings = _find_swings(highs, lows, 5)
    else:
        swings = _find_swings(highs, lows, 5)
    _run_elliott_detectors(indicators, highs, lows, closes, swings)
    indicators["elliott_degree_tf"] = tf  # observability: which TF the waves came from


def _apply_mtf_elliott_alignment(indicators: dict, mtf_candles: dict) -> None:
    """Run the wave detectors on EVERY supplied timeframe and store the
    cross-degree alignment map as ``indicators["elliott_mtf"]``.

    The degree-matched read (_apply_timeframe_matched_elliott) answers
    "what wave is THIS setup's degree in?"; this answers "do the degrees
    AGREE?" — nested with-trend structure across 15m/1h/4h/1d is the
    textbook Elliott entry, while a terminal higher-degree wave argues
    against chasing a lower-degree signal. Uses only the series already
    fetched for mtf (zero extra API calls). Fail-open; mutates
    ``indicators`` only on success.
    """
    from bot.core.elliott import atr_zigzag_pivots, mtf_wave_map
    from bot.core.multi_timeframe import _find_swings

    patterns_by_tf: dict = {}
    for tf, series in (mtf_candles or {}).items():
        if not series or len(series) < 30:
            continue
        try:
            arr = np.asarray(series, dtype=float)
            highs, lows, closes = arr[:, 2], arr[:, 3], arr[:, 4]
            if CONFIG.analyzer.elliott_zigzag_enabled:
                swings = atr_zigzag_pivots(
                    highs, lows, closes,
                    atr_mult=CONFIG.analyzer.elliott_zigzag_atr_mult)
                if not (swings["swing_highs"] or swings["swing_lows"]):
                    swings = _find_swings(highs, lows, 5)
            else:
                swings = _find_swings(highs, lows, 5)
            scratch: dict = {}
            _run_elliott_detectors(scratch, highs, lows, closes, swings)
            patterns_by_tf[tf] = scratch.get("elliott_pattern")
        except Exception as _sp_exc:  # noqa: BLE001 — one bad series never voids the map
            note_signal_path_error("analyzer.mtf_elliott_series", _sp_exc)
            continue
    ew_map = mtf_wave_map(patterns_by_tf)
    if ew_map.get("n_timeframes", 0) >= 2:
        indicators["elliott_mtf"] = ew_map


def _recompute_elliott_indicators(indicators: dict, highs, lows, closes,
                                   atr_mult: float) -> None:
    """Recompute the elliott_* indicators from structural ATR-ZigZag pivots,
    replacing the fixed-fractal read. Gated by the caller; fail-open (leaves
    existing indicators untouched on any error). Mutates ``indicators``.
    """
    from bot.core.elliott import atr_zigzag_pivots
    swings = atr_zigzag_pivots(highs, lows, closes, atr_mult=atr_mult)
    if not (swings["swing_highs"] or swings["swing_lows"]):
        return  # zigzag found nothing structural — keep the fractal read
    # Clear + replace the fractal-derived Elliott set wholesale (clean A/B).
    _run_elliott_detectors(indicators, highs, lows, closes, swings)


def _apply_scalp_session_vwap(indicators: dict, strategy_type: str,
                              mtf_candles: dict) -> None:
    """For scalp/intraday setups, rebuild ``vwap_session`` from the 15m series
    (audit follow-up). The primary 1h session VWAP is a UTC-day average of
    <=24 hourly points — too coarse for a scalp; the 15m series gives ~96
    intraday points. No-op (fail-open) for higher-horizon setups or when 15m
    isn't supplied. Mutates ``indicators``.
    """
    if strategy_type not in ("scalp", "intraday"):
        return
    series = (mtf_candles or {}).get("15m")
    if not series or len(series) < 8:
        return
    arr = np.asarray(series, dtype=float)
    highs, lows, closes, volumes = arr[:, 2], arr[:, 3], arr[:, 4], arr[:, 5]
    times = arr[:, 0]
    tp = (highs + lows + closes) / 3.0
    sv = Analyzer._session_vwap(tp, volumes, times)
    if sv is not None and sv > 0:
        indicators["vwap_session"] = record_level(float(sv))
        indicators["vwap_session_tf"] = "15m"  # observability


def _apply_vwap_setup_anchoring(indicators: dict, strategy_type: str) -> None:
    """Re-point the ``vwap`` value consumers read to the anchor whose horizon
    matches this setup (scalp/intraday→session, swing→rolling-50, position→full
    window). A UTC-day session VWAP is meaningful for a scalp but near-useless
    for a multi-day swing. Fail-open: leaves ``vwap`` untouched when the chosen
    anchor is missing. Records ``vwap_anchor_kind`` for transparency. Mutates
    ``indicators``.
    """
    from bot.core.vwap import select_setup_anchor
    anchors = {
        "session": indicators.get("vwap_session"),
        "rolling50": indicators.get("vwap_50"),
        "full": indicators.get("vwap_full"),
    }
    val, kind = select_setup_anchor(strategy_type, anchors)
    if val is not None:
        # Re-center the σ-bands on the new anchor (audit: bands were built
        # around the session VWAP in _compute_indicators; re-pointing the
        # center without moving the bands left the band-reversion voter and
        # the directional vote referencing two different VWAPs). The band
        # half-width (dispersion) is preserved — only the center moves.
        _old_center = indicators.get("vwap")
        _old_u1 = indicators.get("vwap_upper_1")
        if (_old_center is not None and _old_u1 is not None
                and val != _old_center):
            _dev = float(_old_u1) - float(_old_center)
            if _dev > 0:
                indicators["vwap_upper_1"] = record_level(val + _dev)
                indicators["vwap_lower_1"] = record_level(val - _dev)
                indicators["vwap_upper_2"] = record_level(val + 2 * _dev)
                indicators["vwap_lower_2"] = record_level(val - 2 * _dev)
        indicators["vwap"] = val
        indicators["vwap_anchor_kind"] = kind


# ── Limit entry helper ───────────────────────────────────────────

def _extract_pattern_indicators_impl(indicators: dict, chart_patterns: list) -> None:
    """Derive every typed pattern key the confluence voters read from a raw
    scan_all_chart_patterns result — SHARED by analyze() and scan_read so the
    two paths can never drift (tuning audit: scan_read stored the raw list
    only, silencing every pattern-family voter in /scan scoring).
    """
    indicators["chart_patterns_geo"] = chart_patterns
    # De-correlation (audit fix #5): Wyckoff / Harmonic / Elliott /
    # Fib-extension results vote through their own DEDICATED voters —
    # counting them in the aggregate chart_patterns vote too double-counted
    # the same evidence. The aggregate covers only the purely-geometric
    # patterns (H&S, double top, flags, ...).
    def _has_dedicated_voter(p: dict) -> bool:
        n = p.get("name", "")
        return ("Wyckoff" in n or "Harmonic" in n or "Elliott" in n
                or any(h in n for h in ("Gartley", "Butterfly", "Bat", "Crab"))
                or "Liquidity Sweep" in n
                or ("Fibonacci" in n and "ext" in n.lower()))
    if CONFIG.analyzer.pattern_dedup_enabled:
        agg_patterns = [p for p in chart_patterns if not _has_dedicated_voter(p)]
    else:
        agg_patterns = chart_patterns
    bullish_geo = [p for p in agg_patterns if p.get("signal") == "bullish"]
    bearish_geo = [p for p in agg_patterns if p.get("signal") == "bearish"]
    indicators["chart_patterns_bullish_count"] = len(bullish_geo)
    indicators["chart_patterns_bearish_count"] = len(bearish_geo)
    # Weighted score uses pattern confidence values
    indicators["chart_patterns_bullish_weight"] = round(
        sum(p.get("confidence", 0.5) for p in bullish_geo), 2
    )
    indicators["chart_patterns_bearish_weight"] = round(
        sum(p.get("confidence", 0.5) for p in bearish_geo), 2
    )
    # Extract specific wave patterns for dedicated voters
    for p in chart_patterns:
        name = p.get("name", "")
        if "Wyckoff" in name:
            indicators["wyckoff_pattern"] = p
        elif "Harmonic" in name or any(h in name for h in ("Gartley", "Butterfly", "Bat", "Crab")):
            indicators["harmonic_pattern"] = p
        elif "Elliott" in name:
            # Store ALL Elliott patterns (impulse + corrective + diagonal + WXY)
            # keyed by type to avoid overwrite when multiple are detected.
            if "Impulse" in name or "Truncated" in name or "Extended" in name:
                indicators["elliott_impulse"] = p
            elif "ABC" in name:
                indicators["elliott_corrective"] = p
            elif "Diagonal" in name:
                indicators["elliott_diagonal"] = p
            elif "WXY" in name or "WXYXZ" in name:
                indicators["elliott_wxy"] = p
            # Keep legacy key for backward compatibility
            indicators["elliott_pattern"] = p
        elif "Fibonacci" in name and "ext" in name.lower():
            indicators["fib_extensions"] = p
        elif "Liquidity Sweep" in name:
            # Fallback evidence for the sweep voter when the
            # dedicated module detects nothing (audit: this result
            # was excluded from the aggregate AND had no consumer).
            indicators["chart_sweep"] = p


def _compute_limit_entry(
    current_price: float, atr: float, direction: Direction,
    indicators: dict, closes: np.ndarray,
) -> Optional[float]:
    """Compute a smarter limit entry price using nearby support/resistance.

    For LONG: find a support level slightly below current price (pullback entry).
    For SHORT: find a resistance level slightly above current price.

    Returns a limit price, or None if market entry is best.

    The limit price must be:
      - Within 1 ATR of current price (not too far — order should fill)
      - At least 0.15 ATR better than current (worth waiting for)
      - Based on a real level: EMA, VWAP, Fibonacci, recent swing, or POC
    """
    if atr <= 0 or current_price <= 0:
        return None

    min_improvement = 0.15 * atr  # minimum edge to justify a limit
    max_distance = 1.0 * atr     # don't set limit too far away

    candidates: list[float] = []

    # 1. EMA support/resistance
    ema9 = indicators.get("ema_9")
    ema21 = indicators.get("ema_21")
    if ema9 is not None:
        candidates.append(float(ema9))
    if ema21 is not None:
        candidates.append(float(ema21))

    # 2. VWAP
    vwap = indicators.get("vwap")
    if vwap is not None and vwap > 0:
        candidates.append(float(vwap))

    # 2b. Anchored VWAP (AVWAP from the last structural pivot) — dynamic S/R
    # since the most recent swing. Present only when the gated feature is on.
    vwap_anchored = indicators.get("vwap_anchored")
    if vwap_anchored is not None and vwap_anchored > 0:
        candidates.append(float(vwap_anchored))

    # 3. Volume Profile POC
    poc = indicators.get("poc_price")
    if poc is not None and poc > 0:
        candidates.append(float(poc))

    # 4. PRICE levels from chart patterns. key_levels also carries metadata —
    # bar indices (*_idx), fib RATIOS (w3_fib=1.618, *_retrace*, y_ratio) and
    # booleans (truncated=True; bool is int, so it read as a 1.0 "price") —
    # which slipped into the candidate list and could actually bind as limit
    # prices on sub-$2 symbols (tuning audit). Harvest genuine prices only.
    chart_patterns = indicators.get("chart_patterns_geo", [])
    for p in chart_patterns:
        levels = p.get("key_levels", {})
        for key, val in levels.items():
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            k = str(key).lower()
            if (k.endswith("_idx") or k.endswith("_fib") or "retrace" in k
                    or "ratio" in k or k in ("truncated", "extended_w3", "current_wave")):
                continue
            if val > 0:
                candidates.append(float(val))

    # 5. Recent swing low (LONG) or swing high (SHORT)
    if len(closes) >= 20:
        if direction == Direction.LONG:
            recent_low = float(np.min(closes[-20:]))
            candidates.append(recent_low)
        else:
            recent_high = float(np.max(closes[-20:]))
            candidates.append(recent_high)

    # 6. Fibonacci retracement levels
    fib_levels = {}
    for key in ("fib_236", "fib_382", "fib_500", "fib_618", "fib_786"):
        val = indicators.get(key)
        if val is not None and val > 0:
            candidates.append(float(val))
            fib_levels[key] = float(val)

    # 7. Supply/Demand zone boundaries
    sd_zones = indicators.get("_sd_zones")
    if sd_zones:
        for zone in sd_zones[:3]:  # top 3 zones
            if direction == Direction.LONG and zone.zone_type == "demand":
                candidates.append(zone.zone_high)  # buy at top of demand zone
            elif direction == Direction.SHORT and zone.zone_type == "supply":
                candidates.append(zone.zone_low)  # sell at bottom of supply zone

    # 8. Liquidity sweep suggested entries
    sweeps = indicators.get("liquidity_sweeps", [])
    for sw in sweeps[:2]:
        if isinstance(sw, dict):
            entry = sw.get("level")
            if entry and entry > 0:
                candidates.append(float(entry))

    # Filter candidates: must be a better price within the allowed range
    best_limit = None
    best_improvement = 0.0

    for level in candidates:
        if direction == Direction.LONG:
            # For longs, limit should be BELOW current price (buy cheaper)
            improvement = current_price - level
            if improvement >= min_improvement and improvement <= max_distance:
                if improvement > best_improvement:
                    best_improvement = improvement
                    best_limit = level
        else:
            # For shorts, limit should be ABOVE current price (sell higher)
            improvement = level - current_price
            if improvement >= min_improvement and improvement <= max_distance:
                if improvement > best_improvement:
                    best_improvement = improvement
                    best_limit = level

    return best_limit


# Re-export for backward compatibility (tests import from here)
__all__ = ["Analyzer", "Regime", "_ema", "_compute_adx", "_sanitize_symbol"]


#: Who decided a thesis, read off the source it was stamped with.
DECIDED_BY_LLM = "llm"
DECIDED_BY_RULES = "rules"


def thesis_decided_by(source: object) -> Optional[str]:
    """``DECIDED_BY_LLM`` for the model's own call (``LLM_<tier>``, a fallback
    provider's, a cached copy of either), ``DECIDED_BY_RULES`` for the rule
    engine's under any of its routes (``RULE_ENGINE_DECIDES`` when LLM_DECIDES
    is off, a budget or throttle fallback), and None for anything else: a
    recorded replay, a hand-typed ticket, a source nobody stamped. None is not
    "the rules"; a surface that cannot tell says nothing about who decided.

    An idea carries the source as ``model_provider`` (a rule thesis has no
    model name, and the LLM's names its model under ``model_used``).
    """
    s = str(source or "")
    if s.startswith("LLM_"):
        return DECIDED_BY_LLM
    if s.startswith("RULE_ENGINE"):
        return DECIDED_BY_RULES
    return None


def _calibration_llm_fields(thesis: dict) -> dict:
    """The calibration row's model fields: the LLM's own call, and who decided.

    The production readout's source split, the recorded-LLM replay and the
    C2 study read `llm_*` as the model's call. Under LLM_DECIDES off the
    thesis is the rule engine's, so those fields come from the shadow call;
    with no shadow they describe the thesis, as every rule-engine row always
    has.
    """
    row = thesis.get("shadow_llm") or thesis
    conf = row.get("confidence")
    try:
        conf_f = max(0.0, min(1.0, float(conf))) if conf is not None else 0.0
    except (TypeError, ValueError):
        conf_f = 0.0
    return {
        "llm_model": row.get("model_used", "rule_engine"),
        "llm_source": row.get("source", "unknown"),
        "llm_direction": row.get("direction"),
        "llm_confidence_raw": round(conf_f, 4),
        "decided_by": thesis.get("source", "unknown"),
        "decision_direction": thesis.get("direction"),
        "prompt_hash": row.get("prompt_hash", ""),
    }


def _shadow_narration(thesis: dict) -> str:
    """The LLM's read on an idea the rule engine decided, marked as such.

    Empty when the LLM decided (its reasoning is the thesis's own) or when no
    LLM call was made. Its side is named, so a read that disagrees with the
    decision says so instead of reading as the decision's argument.
    """
    shadow = thesis.get("shadow_llm") if isinstance(thesis, dict) else None
    if not isinstance(shadow, dict):
        return ""
    text = str(shadow.get("reasoning") or "").strip()
    if not text:
        return ""
    side = shadow.get("direction") or "no side"
    agree = "agrees" if side == thesis.get("direction") else "disagrees"
    return f" | Model's read ({side}, {agree}; not used to decide): {text}"


def _llm_confidence_on_record(thesis: dict) -> Optional[float]:
    """The LLM's own confidence, or None when the LLM did not give one.

    Under LLM_DECIDES off the thesis is the rule engine's, so its confidence
    is not the LLM's; the shadow call's is. A thesis the LLM decided carries
    its own, as before; a rule-engine thesis with no LLM behind it (a
    backtest) keeps the value it always recorded here.
    """
    if thesis.get("source") == "RULE_ENGINE_DECIDES":
        shadow = thesis.get("shadow_llm")
        if not isinstance(shadow, dict) or shadow.get("confidence") is None:
            return None
        try:
            return round(float(shadow["confidence"]), 4)
        except (TypeError, ValueError):
            return None
    return round(float(thesis.get("confidence", 0.0)), 4)


def leverage_capped_levels(direction: Direction, entry: float, stop_loss: float,
                           take_profit: float) -> tuple[float, float, Optional[str]]:
    """``(stop, target, sentence)``: a stop tightened to the margin-risk cap.

    SL distance x leverage is the share of the margin a stop takes; past
    ``MAX_MARGIN_RISK_PCT`` the stop is pulled in to the cap and the target
    with it, keeping the reward:risk. Measured at the VENUE's standard, the
    leverage the risk gate measures this cap at, against the cap read the one
    way (`margin_risk_cap_pct`): unset, a 6% stop at any venue leverage, as at
    5x. ``sentence`` is None when nothing moved.

    It sat inline in a 900-line analysis no test runs end to end, reading
    ``default_leverage`` raw; at the 10x venue standard with the cap at 30 it
    would have halved every stop the analyzer allows.
    """
    from bot.core.leverage import margin_risk_cap_pct, order_standards
    pair = order_standards(CONFIG.exchange, None)
    leverage = pair.venue
    if leverage <= 1 or entry <= 0:
        return stop_loss, take_profit, None
    sl_dist_pct = abs(entry - stop_loss) / entry
    margin_risk_pct = sl_dist_pct * leverage * 100  # % of margin at risk
    max_margin_risk = margin_risk_cap_pct(CONFIG.risk.max_margin_risk_pct, pair)
    if margin_risk_pct <= max_margin_risk:
        return stop_loss, take_profit, None
    max_sl_dist_pct = max_margin_risk / (leverage * 100)
    old_sl_dist = abs(entry - stop_loss)
    new_sl_dist = entry * max_sl_dist_pct
    # Preserve R:R ratio by scaling TP proportionally
    old_tp_dist = abs(take_profit - entry)
    rr_ratio = old_tp_dist / old_sl_dist if old_sl_dist > 0 else 1.2
    new_tp_dist = new_sl_dist * rr_ratio
    if direction == Direction.LONG:
        stop_loss, take_profit = entry - new_sl_dist, entry + new_tp_dist
    else:
        stop_loss, take_profit = entry + new_sl_dist, entry - new_tp_dist
    return stop_loss, take_profit, (
        f"SL tightened for leverage: {margin_risk_pct:.1f}% margin risk → "
        f"{max_margin_risk:.1f}% (SL dist {sl_dist_pct*100:.2f}% → "
        f"{max_sl_dist_pct*100:.2f}%)")


def market_stop_levels(direction: Direction, entry: float, stop_loss: float,
                       take_profit: float) -> tuple[float, float, Optional[str]]:
    """The stop volatility and structure set, and the target beside it.

    Leverage is derived from this distance at the risk gate. The old
    tightening (`leverage_capped_levels`) runs only when
    ``LEVERAGE_FROM_STOP_ENABLED`` is off.
    """
    if getattr(CONFIG.risk, "leverage_from_stop_enabled", True):
        return stop_loss, take_profit, None
    return leverage_capped_levels(direction, entry, stop_loss, take_profit)


def funding_contrarian_adjustment(funding_rate, direction: Direction
                                  ) -> tuple[float, str]:
    """``(confidence delta, note)`` for an extreme funding print.

    ``(0.0, "")`` when ``FUNDING_CONTRARIAN_TILT_ENABLED`` is off, when the
    rate is unreadable, or when it is inside 5bp. The carry-cost haircut is
    a different flag.
    """
    if not getattr(CONFIG.analyzer, "funding_contrarian_tilt_enabled", False):
        return 0.0, ""
    try:
        fr = float(funding_rate)
    except (TypeError, ValueError):
        return 0.0, ""
    if abs(fr) <= 0.0005:
        return 0.0, ""
    if fr < -0.0005 and direction == Direction.LONG:
        return 0.03, f"Extreme negative funding ({fr:.4%}) favors LONG"
    if fr > 0.0005 and direction == Direction.SHORT:
        return 0.03, f"Extreme positive funding ({fr:.4%}) favors SHORT"
    if fr < -0.0005 and direction == Direction.SHORT:
        return -0.02, f"Extreme negative funding ({fr:.4%}) opposes SHORT"
    if fr > 0.0005 and direction == Direction.LONG:
        return -0.02, f"Extreme positive funding ({fr:.4%}) opposes LONG"
    return 0.0, ""


def smart_money_direct_adjustment(composite, direction: Direction) -> float:
    """Confidence delta from a smart-money score, or 0 when the boost is off.

    The confluence voter already counts this flow. ``SMART_MONEY_BOOST_ENABLED``
    is the extra direct nudge, and it ships off.
    """
    if not getattr(CONFIG.analyzer, "smart_money_boost_enabled", False):
        return 0.0
    try:
        score = float(composite)
    except (TypeError, ValueError):
        return 0.0
    if abs(score) <= 0.3:
        return 0.0
    if direction == Direction.LONG and score > 0:
        return 0.05 * score
    if direction == Direction.SHORT and score < 0:
        return 0.05 * abs(score)
    if score != 0:
        return -0.03 * abs(score)
    return 0.0


class Analyzer:
    """Produces TradeIdea objects from raw market signals.

    LLM optimization:
      - Multi-tier routing: different providers for scan vs thesis vs learning
        e.g. Groq for speed-critical scans, Gemini 3.1 Pro for thesis reasoning
      - Prompt compression: strips redundant whitespace, enforces hard cap
      - Structured JSON output mode where possible (fewer tokens, reliable parsing)
      - Per-category cost tracking via CostTracker
      - Async rate limiting to stay within provider RPM limits
    """

    # Model routing: use configured model, or fall back to defaults
    # When using non-OpenAI providers (Groq, Qwen, etc.), both tiers use the same model
    SCAN_MODEL = "gpt-4o-mini"     # overridden by CONFIG.llm.model if set
    THESIS_MODEL = "gpt-4o"        # overridden by CONFIG.llm.model if set

    # Shared pattern-indicator derivation (analyze() + scan_read parity).
    _extract_pattern_indicators = staticmethod(_extract_pattern_indicators_impl)

    def __init__(self, cost_tracker: Optional["CostTracker"] = None) -> None:  # noqa: F821
        # Build LLM client — supports 10 providers via BYOK system
        # Resolve provider config (runtime BYOK overrides .env)
        self._llm_config = self._resolve_llm_config()
        self._llm = self._build_llm_client()
        # Per-loop twins of the operator clients (`_on_this_loop`).
        self._client_home: dict = {}
        self._loop_twins: dict = {}
        # Offline thesis hook (backtest recorded-LLM replay). None in live/paper;
        # set to a callable(signal, indicators, as_of) -> thesis|None by the
        # backtest for deterministic parity. See bot/backtest/recorded_llm.py.
        self._offline_thesis_fn = None
        # Cross-asset tracker (engine-owned; assigned after engine builds it).
        # Read only by the dark cross_asset voter — None means no votes.
        self.cross_asset_tracker = None
        # Confidence calibrator (Phase A): lazily loaded from disk. ``False`` is
        # the "looked, none on disk" sentinel so we don't re-stat every analyze().
        self._calibrator = None
        # Rolling per-voter vote history ((symbol, timeframe) -> bars) read by
        # the measured voter de-correlation. Bounded; see voter_correlation.py.
        from bot.core.voter_correlation import VoterVoteHistory
        self._voter_vote_history = VoterVoteHistory()

        # Multi-tier routing: resolve separate configs for scan vs thesis
        self._scan_config = resolve_tier_config(LLMTier.SCAN, self._llm_config) if self._llm_config else None
        self._thesis_config = resolve_tier_config(LLMTier.THESIS, self._llm_config) if self._llm_config else None
        self._scan_client = self._build_client_for_config(self._scan_config)
        self._thesis_client = self._build_client_for_config(self._thesis_config)

        # Admin tier routing: premium models for admin users
        self._admin_scan_config = resolve_tier_config(LLMTier.SCAN, self._llm_config, is_admin=True) if self._llm_config else None
        self._admin_thesis_config = resolve_tier_config(LLMTier.THESIS, self._llm_config, is_admin=True) if self._llm_config else None
        self._admin_scan_client = self._build_client_for_config(self._admin_scan_config)
        self._admin_thesis_client = self._build_client_for_config(self._admin_thesis_config)

        # When a non-OpenAI provider is used, use the configured model
        # for both tiers instead of OpenAI-specific model names
        resolved_model = self._llm_config.model if self._llm_config else ""
        if resolved_model and self._llm_config and self._llm_config.provider != "openai":
            self.SCAN_MODEL = resolved_model
            self.THESIS_MODEL = resolved_model
        elif CONFIG.llm.base_url and CONFIG.llm.model:
            self.SCAN_MODEL = CONFIG.llm.model
            self.THESIS_MODEL = CONFIG.llm.model

        # Override model names from tier configs if they have different providers
        if self._scan_config and self._scan_config != self._llm_config:
            self.SCAN_MODEL = self._scan_config.model
        if self._thesis_config and self._thesis_config != self._llm_config:
            self.THESIS_MODEL = self._thesis_config.model

        self._llm_calls_today: int = 0
        self._llm_day: str = ""  # YYYY-MM-DD, reset counter on new day
        self._cost = cost_tracker
        # LLM health tracking (proactive-monitor degrade alert). A thesis that
        # ATTEMPTED the LLM but exhausted every provider and fell to the rule
        # engine (RULE_ENGINE_FALLBACK) is the live "quota exhausted → brain
        # offline" signature. Rule-engine-by-design (tier 1, never called the
        # LLM) does NOT touch these counters, so the streak only rises on real
        # provider failure. The streak resets to 0 on the next LLM success.
        self._llm_degraded_streak: int = 0        # consecutive all-provider fails
        # The fallback chain's per-provider outcomes, scoped to the CURRENT
        # streak. `_llm_last_chain_walk` is the handoff out of
        # `_try_llm_fallback`; this is the copy the health snapshot reports,
        # so a walk from a call that later succeeded can never be read as
        # evidence for a streak it does not belong to.
        self._llm_last_chain_walk: list[dict] = []
        self._llm_degraded_walk: Optional[list[dict]] = None
        # Chat calls where every provider failed. Kept SEPARATE from the
        # streak above on purpose — see note_llm_chat_failed.
        self._llm_chat_failures: int = 0
        self._llm_chat_last_error: str = ""
        self._llm_chat_last_monotonic: float = 0.0
        self._llm_last_ok_monotonic: float = 0.0  # last successful LLM thesis
        self._llm_degraded_since_monotonic: float = 0.0  # when the streak began
        self._llm_last_error: str = ""            # last primary-provider error
        # Async rate limiter: prevent 429s without blocking the event loop
        from bot.utils.rate_limiter import AsyncRateLimiter
        # #43: cap RPM from the dedicated per-provider config, NOT the daily
        # budget. daily_call_limit/24*60 worked out to thousands of RPM, so the
        # limiter never throttled and never prevented a 429.
        self._rate_limiter = AsyncRateLimiter(
            max_rpm=int(getattr(CONFIG.llm, "max_rpm", 40)) or 40,
            name="llm",
        )
        # Token optimization: semantic cache + stats
        self._llm_cache = SemanticLLMCache(
            max_size=CONFIG.cache.max_size,
            default_ttl=CONFIG.cache.ttl_seconds,
        )
        self._opt_stats = OptimizationStats()
        # Advanced modules
        self._mtf = MTFConfluence()
        self._smart_money = SmartMoneyEngine()
        self._sentiment = SentimentEngine()
        self._strategy_selector = StrategySelector()
        self._explainability = ExplainabilityEngine()
        # The last rejected analysis of ANY symbol, stamped `at`; readers filter both
        self._last_rejection_diag: Optional[dict] = None
        # Structured no-trade reasons per symbol (audit fix #8): every analyzer
        # skip path records WHY, so callers (/whynot, dashboard, learning) can
        # enumerate skip reasons instead of scraping the audit log.
        self._no_trade_reasons: dict[str, dict] = {}
        # Every analysis's outcome, by symbol and time (bot/core/why_not.py).
        # None until the bot's engine attaches one: a backtest's or a script's
        # analyzer keeps no record nobody reads.
        self.why_not: Optional["WhyNotLog"] = None
        # Regime persistence: smooth out single-bar whipsaw changes
        self._regime_history: list[tuple[str, str]] = []  # (symbol, regime_value)
        self._current_regimes: dict[str, Regime] = {}  # per-symbol smoothed regime

    def _record_no_trade(self, symbol: str, stage: str, reason: str, **data) -> None:
        """Record a structured no-trade reason (audit fix #8). Best-effort —
        never raises into the analysis path."""
        try:
            entry = {
                "symbol": symbol,
                "stage": stage,
                "reason": reason,
                "ts": datetime.now(UTC).isoformat(),
                **data,
            }
            self._no_trade_reasons[symbol] = entry
            self._last_rejection_diag = {**entry, "at": time.time()}
            if self.why_not is not None:
                self.why_not.analysed(symbol, stage, reason)
        except Exception as _sp_exc:
            note_signal_path_error("analyzer.record_no_trade", _sp_exc)

    def get_no_trade_reason(self, symbol: str) -> Optional[dict]:
        """Structured reason why the last analysis of `symbol` produced no
        trade, or None if the last analysis produced an idea."""
        return self._no_trade_reasons.get(symbol)

    def _resolve_llm_config(self) -> Optional[LLMConfig]:
        """Build LLMConfig from BYOK runtime or .env config."""
        # Check BYOK runtime override first
        env_config = LLMConfig(
            provider=LLMProvider(CONFIG.llm.provider) if CONFIG.llm.provider else LLMProvider.OPENAI,
            api_key=CONFIG.llm.api_key,
            model=CONFIG.llm.model,
            base_url=CONFIG.llm.base_url,
            temperature=CONFIG.llm.temperature,
            top_p=CONFIG.llm.top_p,
            max_tokens=CONFIG.llm.max_tokens,
            timeout_seconds=CONFIG.llm.timeout_seconds,
        )
        return BYOK.get_active_config(env_config)

    def _build_llm_client(self):
        """Create LLM client from resolved config."""
        return self._build_client_for_config(self._resolve_llm_config())

    @staticmethod
    def _build_client_for_config(cfg):
        """Create LLM client from a specific config."""
        if cfg is None or not cfg.is_configured():
            return None
        try:
            return create_llm_client(cfg)
        except ImportError as e:
            audit(trade_log, f"LLM SDK import error: {e}", action="llm_init", result="FAIL")
            return None

    @staticmethod
    def _resolve_user_llm_config(user_id):
        """Build an LLMConfig from a user's own saved provider + (decrypted) key,
        or None to fall back to the operator config. Pure-ish (a DB read) and
        side-effect free so it is unit-testable. Returns None when: per-user is
        not applicable, the user has no key, the provider is unknown, or anything
        errors (fail-open)."""
        try:
            from bot.db.models import get_user_settings, settings_user_id
            from bot.llm.provider import LLMConfig, LLMProvider
            uid = settings_user_id(user_id)
            if uid is None:
                return None
            settings = get_user_settings(uid)
            key = (settings.llm_api_key or "").strip()
            if not key:
                return None
            try:
                provider = LLMProvider(settings.llm_provider)
            except ValueError:
                return None
            cfg = LLMConfig(provider=provider, api_key=key)
            return cfg if cfg.is_configured() else None
        except Exception as exc:
            logger.debug("per-user LLM config resolve failed for %s: %s", user_id, exc)
            return None

    def _maybe_user_client(self, user_id):
        """Return (client, cfg) routed to the user's OWN LLM key, or (None, None)
        to use the operator client. Gated by CONFIG.analyzer.per_user_llm_enabled;
        fail-open on any error."""
        try:
            if user_id is None or not getattr(CONFIG.analyzer, "per_user_llm_enabled", False):
                return None, None
            cfg = self._resolve_user_llm_config(user_id)
            if cfg is None:
                return None, None
            client = self._build_client_for_config(cfg)
            if client is None:
                return None, None
            return client, cfg
        except Exception as exc:
            logger.debug("per-user LLM client resolve failed for %s: %s", user_id, exc)
            return None, None

    def _maybe_tier_client(self, user_tier, use_full_model: bool):
        """Return (client, cfg, model) routed by the user's TIER to operator-funded
        premium models (elite/pro/admin), or (None, None, None) to keep the
        default. Gated by CONFIG.analyzer.per_user_llm_tiers_enabled; fail-open.
        BYOK (the user's own key) takes precedence and is applied before this."""
        try:
            if not getattr(CONFIG.analyzer, "per_user_llm_tiers_enabled", False):
                return None, None, None
            from bot.llm.provider import routing_for_user_tier, resolve_tier_config
            table = routing_for_user_tier(user_tier)
            if table is None or self._llm_config is None:
                return None, None, None
            task_tier = LLMTier.THESIS if use_full_model else LLMTier.SCAN
            cfg = resolve_tier_config(task_tier, self._llm_config, routing_override=table)
            client = self._build_client_for_config(cfg)
            if client is None:
                return None, None, None
            return client, cfg, cfg.model
        except Exception as exc:
            logger.debug("per-user tier client resolve failed for tier=%s: %s", user_tier, exc)
            return None, None, None

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """Rough token estimate (~4 chars/token) for billable LLM calls whose
        provider/helper does not return a usage object — used only by the
        cascading-fallback cost accounting so the dollar guard sees approximate
        spend rather than zero. Never less than 1 for non-empty text."""
        if not text:
            return 0
        return max(1, len(text) // 4)

    def _llm_cache_scope(self, signal, indicators, is_admin, user_id, user_tier) -> str:
        """Routing-identity salt for the semantic-cache key (deep-audit medium).

        The semantic cache keys on bucketed market conditions only, so a cached
        thesis is reused for any request with the same buckets — regardless of
        which model produced it. But the answering model depends on:
          - the pipeline tier (tier 1 = rule engine, tier 2 = scan model,
            tier 3 = thesis model),
          - the admin/basic boundary (admins use premium operator clients),
          - a user's BYOK key (their own provider answers), and
          - their premium tier (elite/pro map to premium operator models).
        Salting the key with these dimensions stops a premium/admin/BYOK thesis
        (or a tier-1 rule result) from leaking to a basic user, and vice-versa.

        Cheap and side-effect-free: classify_tier is pure; the BYOK/tier
        dimensions are derived from config flags + identity without building any
        client or reading the key. Fail-open: any error yields a coarse salt
        rather than raising on the hot path."""
        parts = []
        try:
            parts.append(f"t{TieredPipeline.effective_tier(indicators, signal)}")
        except Exception:
            parts.append("t?")
        parts.append("admin" if is_admin else "user")
        # BYOK: when per-user LLM is enabled, each user may be answered by their
        # OWN provider/key, so isolate every user_id into its own namespace.
        if user_id is not None and getattr(CONFIG.analyzer, "per_user_llm_enabled", False):
            parts.append(f"byok:{user_id}")
        # Tier routing: when enabled, the user's tier selects premium operator
        # models, so a premium-tier thesis must not be served to a basic user.
        if user_tier is not None and getattr(CONFIG.analyzer, "per_user_llm_tiers_enabled", False):
            parts.append(f"tier:{user_tier}")
        return "|".join(parts)

    def _on_this_loop(self, client, cfg):
        """``client``, or its twin built for the event loop running now.

        The operator clients are built once, in ``__init__``, and an SDK
        client pools its HTTP connections on the loop that first used them.
        The background batch analyses on the scan lane's own loop and a
        user's analysis runs on the engine loop, so a pooled connection
        reached the other loop and raised "bound to a different event loop".
        The SDK retried two or three times, a busy batch left more stale
        connections than that, and the thesis fell back to the rule engine
        without saying why. The first loop that uses a client keeps it; any
        other loop gets its own, built from the same config, once.
        (`MarketScanner._client_on_this_loop` is the same rule for ccxt.)
        """
        if client is None or cfg is None:
            return client
        try:
            loop = id(asyncio.get_running_loop())
        except RuntimeError:
            return client
        homes = getattr(self, "_client_home", None)
        twins = getattr(self, "_loop_twins", None)
        if homes is None or twins is None:
            homes, twins = {}, {}
            self._client_home, self._loop_twins = homes, twins
        # Keyed by identity, holding the client itself, so an id is never
        # reused while the entry lives and an unhashable client still works.
        home_loop, _held = homes.setdefault(id(client), (loop, client))
        if home_loop == loop:
            return client
        key = (loop, id(client))
        twin = twins.get(key)
        if twin is None:
            twin = self._build_client_for_config(cfg)
            if twin is None:
                return client
            twins[key] = twin
        return twin

    def refresh_llm_client(self) -> None:
        """Refresh LLM client after BYOK /setllm change."""
        # Twins of the clients being replaced are not the new config's.
        self._client_home = {}
        self._loop_twins = {}
        self._llm_config = self._resolve_llm_config()
        self._llm = self._build_llm_client()
        # Refresh tier-specific clients
        self._scan_config = resolve_tier_config(LLMTier.SCAN, self._llm_config) if self._llm_config else None
        self._thesis_config = resolve_tier_config(LLMTier.THESIS, self._llm_config) if self._llm_config else None
        self._scan_client = self._build_client_for_config(self._scan_config)
        self._thesis_client = self._build_client_for_config(self._thesis_config)
        # Admin tier configs too — /ultra and /settier change what admin
        # routing resolves to, and these were previously only set at init.
        self._admin_scan_config = resolve_tier_config(LLMTier.SCAN, self._llm_config, is_admin=True) if self._llm_config else None
        self._admin_thesis_config = resolve_tier_config(LLMTier.THESIS, self._llm_config, is_admin=True) if self._llm_config else None
        self._admin_scan_client = self._build_client_for_config(self._admin_scan_config)
        self._admin_thesis_client = self._build_client_for_config(self._admin_thesis_config)
        # Update model routing for non-OpenAI providers
        if self._llm_config and self._llm_config.model:
            provider = self._llm_config.provider
            if isinstance(provider, LLMProvider):
                provider_str = provider.value
            else:
                provider_str = str(provider)
            if provider_str != "openai":
                self.SCAN_MODEL = self._llm_config.model
                self.THESIS_MODEL = self._llm_config.model
        # Override from tier configs
        if self._scan_config and self._scan_config != self._llm_config:
            self.SCAN_MODEL = self._scan_config.model
        if self._thesis_config and self._thesis_config != self._llm_config:
            self.THESIS_MODEL = self._thesis_config.model

    def _get_calibrator(self):
        """Lazily load the confidence calibrator from disk (once). Returns the
        calibrator or None. Cached so repeated analyze() calls don't re-read."""
        if self._calibrator is None:
            try:
                from bot.learning.confidence_calibration import ConfidenceCalibrator
                self._calibrator = ConfidenceCalibrator.load() or False
            except Exception as exc:
                logger.debug("Calibrator load failed: %s", exc)
                self._calibrator = False
        return self._calibrator or None

    def refresh_calibrator(self) -> None:
        """Force a reload of the calibrator on the next analyze() (after a refit)."""
        self._calibrator = None

    async def analyze(self, signal: MarketSignal, candles: list[list[float]], order_flow=None,
                       candles_4h=None, candles_1d=None, is_admin: bool = False,
                       as_of: Optional[datetime] = None, user_id=None, user_tier=None,
                       mtf_candles: Optional[dict] = None,
                       timeframe: str = "1h",
                       background: bool = False,
                       basis=None, market_cap=None) -> Optional[TradeIdea]:
        """
        Full analysis pipeline:
        1. Compute technical indicators from OHLCV candles.
        2. Detect market regime via ADX.
        3. Run multi-timeframe analysis (if HTF candles available).
        4. Run smart money analysis (if order flow available).
        5. Select strategy mode based on regime + context.
        6. Score confluence across all indicator voters.
        7. Ask LLM for a directional thesis (or rule-based fallback).
        8. Structure the result as a TradeIdea with explainability report.
        Returns None if conviction is too low (<0.5).
        """
        if len(candles) < CONFIG.analyzer.min_candles:
            audit(trade_log, "Not enough candle data", action="analyze",
                  result="SKIP", data={"symbol": signal.symbol})
            self._record_no_trade(signal.symbol, "data", "not enough candles",
                                  candles=len(candles))
            return None

        # Validate candle data integrity before processing (audit fix #9):
        # field count, NaN/positivity on OHLC, volume/timestamp finiteness,
        # ascending timestamp order and duplicate-bar removal — an out-of-order
        # or duplicated exchange batch silently skews cumulative VWAP and the
        # session anchor otherwise.
        try:
            for i, c in enumerate(candles):
                if len(c) < 5:
                    raise ValueError(f"Candle {i} has {len(c)} fields (need >=5)")
            times = np.array([c[0] for c in candles], dtype=float)  # epoch ms (ccxt)
            if not np.all(np.isfinite(times)):
                raise ValueError("Non-finite timestamps")
            # Sort ascending + de-duplicate by timestamp (keep the LAST record
            # for a duplicated bar — the freshest snapshot of that candle).
            order = np.argsort(times, kind="stable")
            if not np.array_equal(order, np.arange(len(times))):
                candles = [candles[int(i)] for i in order]
                times = times[order]
            if len(times) > 1:
                dup = np.concatenate([times[1:] == times[:-1], [False]])
                if np.any(dup):
                    keep = ~dup
                    candles = [c for c, k in zip(candles, keep) if k]
                    times = times[keep]
            if len(candles) < CONFIG.analyzer.min_candles:
                raise ValueError("Too few candles after de-duplication")
            opens = np.array([c[1] for c in candles], dtype=float)
            highs = np.array([c[2] for c in candles], dtype=float)
            lows = np.array([c[3] for c in candles], dtype=float)
            closes = np.array([c[4] for c in candles], dtype=float)
            volumes = np.array([c[5] if len(c) > 5 else 0 for c in candles], dtype=float)
            # Reject NaN/Inf in OHLC data; volume gets sanitized (a missing
            # volume must not kill analysis, but NaN must not reach VWAP).
            for name, arr in [("opens", opens), ("highs", highs), ("lows", lows), ("closes", closes)]:
                if not np.all(np.isfinite(arr)):
                    raise ValueError(f"Non-finite values in {name}")
                if np.any(arr <= 0):
                    raise ValueError(f"Non-positive values in {name}")
            volumes = np.where(np.isfinite(volumes) & (volumes >= 0), volumes, 0.0)
        except (ValueError, IndexError, TypeError) as exc:
            audit(trade_log, f"Invalid candle data: {exc}", action="analyze",
                  result="SKIP", data={"symbol": signal.symbol, "error": str(exc)})
            self._record_no_trade(signal.symbol, "data", f"invalid candle data: {exc}")
            return None

        # A FROZEN FEED IS NOT A FRESH ONE. Every other freshness stamp on this
        # path is the wall clock at analysis (the idea's ``timestamp``, the
        # scanner's), so a venue that stopped printing bars produced ideas that
        # read "0 s old" at the risk gate. The newest row's own time is the one
        # reading that belongs to the market. Clock: ``as_of`` when a replay
        # names its bar time (the repo's "as_of is None means live" idiom, as
        # the cooldown gate reads it), else the wall clock.
        _bar_now_ms = (as_of.timestamp() if as_of is not None else time.time()) * 1000.0
        _bar_close_ms = period_end_ms(float(times[-1]), timeframe)
        _bar_age_s = newest_closed_bar_age(candles, timeframe, _bar_now_ms)
        _bar_ok, _bar_line = bar_freshness_verdict(
            _bar_age_s, timeframe, bar_freshness_max_periods())
        if not _bar_ok:
            _tick_at = getattr(signal, "ticker_ts", None)
            audit(trade_log, f"Stale feed: {_bar_line}", action="analyze", result="SKIP",
                  data={"symbol": signal.symbol, "timeframe": timeframe,
                        "bar_age_s": None if _bar_age_s is None else round(_bar_age_s, 1),
                        "ticker_age_s": (None if _tick_at is None else
                                         round(_bar_now_ms / 1000.0 - _tick_at.timestamp(), 1))})
            self._record_no_trade(signal.symbol, "stale_feed", _bar_line)
            return None

        indicators = self._compute_indicators(highs, lows, closes, volumes, opens=opens, times=times)
        if indicators is None:
            audit(trade_log, "Indicator computation failed (insufficient data)", action="analyze",
                  result="SKIP", data={"symbol": signal.symbol, "candles": len(candles)})
            self._record_no_trade(signal.symbol, "indicators",
                                  "indicator computation failed", candles=len(candles))
            return None

        # Data-quality stamp (audit fix #10): below 50 bars the SMA-50 trend
        # check, vwap_50 anchor and the full 50-bar fib window are silently
        # unavailable/shrunken — record it so downstream (and the operator)
        # can see a thin-window signal for what it is.
        indicators["data_bars"] = int(len(closes))
        indicators["data_thin"] = bool(len(closes) < 50)

        # Candlestick pattern detection (needs opens)
        candle_patterns = _detect_candlestick_patterns(opens, highs, lows, closes)
        if candle_patterns:
            indicators["candle_patterns"] = candle_patterns
            # Summarize bullish/bearish pattern counts for confluence
            bullish_patterns = [k for k, v in candle_patterns.items() if v == "bullish"]
            bearish_patterns = [k for k, v in candle_patterns.items() if v == "bearish"]
            indicators["candle_bullish_count"] = len(bullish_patterns)
            indicators["candle_bearish_count"] = len(bearish_patterns)
            # Strength-weighted sums (audit fix #14): a three-candle formation
            # is stronger evidence than a lone small-bar pattern.
            indicators["candle_bullish_strength"] = round(
                sum(_CANDLE_STRENGTH.get(k, 1.0) for k in bullish_patterns), 2)
            indicators["candle_bearish_strength"] = round(
                sum(_CANDLE_STRENGTH.get(k, 1.0) for k in bearish_patterns), 2)

        # ── Geometric chart pattern detection (H&S, double top/bottom, flags, etc.) ──
        chart_patterns = scan_all_chart_patterns(
            opens, highs, lows, closes, volumes=volumes,
        )
        if chart_patterns:
            Analyzer._extract_pattern_indicators(indicators, chart_patterns)

        # ── Advanced Elliott: structural ATR-ZigZag pivots (gated, default off) ──
        # Replaces the fixed 5-bar fractal Elliott read with one built on
        # ATR-normalized ZigZag pivots, which filter out the noise wiggles the
        # fractal keeps. Fail-open; byte-identical when the flag is off.
        if CONFIG.analyzer.elliott_zigzag_enabled:
            try:
                _recompute_elliott_indicators(
                    indicators, highs, lows, closes,
                    atr_mult=CONFIG.analyzer.elliott_zigzag_atr_mult)
            except Exception as exc:
                system_log.debug("Elliott ZigZag recompute skipped: %s", exc)

        # ── Divergence Scanner ──
        try:
            from bot.core.divergence import scan_divergences, divergence_to_labeled_votes
            div_signals = scan_divergences(closes, volumes, lookback=CONFIG.analyzer.divergence_lookback)
            if div_signals:
                div_votes, div_weights, div_labels = divergence_to_labeled_votes(div_signals)
                indicators["_div_votes"] = div_votes
                indicators["_div_weights"] = div_weights
                indicators["_div_labels"] = div_labels
                indicators["divergences"] = [
                    {"type": s.div_type, "indicator": s.indicator, "confidence": s.confidence, "description": s.description}
                    for s in div_signals[:3]  # top 3
                ]
        except Exception as exc:
            system_log.debug("Divergence scan failed: %s", exc)

        # ── Volume Profile ──
        try:
            # Reuse the histogram _compute_indicators already built when the
            # parameters are equivalent (default 50 bins; ticker within 0.1%
            # of the last close, so the categorical fields match). Otherwise
            # recompute with the configured bins — behavior identical.
            _vp_cached = indicators.get("_vp_basic")
            _lc = float(closes[-1]) if len(closes) else 0.0
            if (_vp_cached is not None
                    and CONFIG.analyzer.volume_profile_bins == 50
                    and _lc > 0
                    and abs(signal.price - _lc) / _lc < 0.001):
                vp = _vp_cached
            else:
                vp = compute_volume_profile(
                    highs, lows, closes, volumes,
                    num_bins=CONFIG.analyzer.volume_profile_bins,
                    current_price=signal.price,
                )
            if vp is not None:
                indicators["volume_profile"] = {
                    "poc": vp.poc, "vah": vp.vah, "val": vp.val,
                    "price_vs_poc": vp.price_vs_poc,
                    "in_value_area": vp.price_in_value_area,
                    "skew": vp.profile_skew,
                }
                indicators["_vp_result"] = vp
        except Exception as exc:
            system_log.debug("Volume profile failed: %s", exc)

        # ── Smart-money concepts: FVG / equal-level pools / premium-discount ──
        if CONFIG.analyzer.smc_voters_enabled:
            try:
                from bot.core.smc import (equal_level_pools, find_fvgs, fvg_vote,
                                          premium_discount)
                _smc_atr = indicators.get("atr", 0.0) or 0.0
                if _smc_atr > 0 and len(closes) >= 30:
                    _fvgs = find_fvgs(highs, lows, closes)
                    _fv, _fw = fvg_vote(_fvgs, float(closes[-1]), _smc_atr)
                    _pools = equal_level_pools(highs, lows, _smc_atr)
                    _pd = premium_discount(highs, lows, closes,
                                           window=min(100, len(closes)))
                    indicators["_smc"] = {
                        "fvg_vote": _fv, "fvg_weight": _fw,
                        "eqh": _pools["eqh"], "eql": _pools["eql"],
                        "premium_discount": _pd,
                    }
                    indicators["fvg_count_unfilled"] = sum(
                        1 for g in _fvgs if not g.filled)
            except Exception as exc:
                system_log.debug("SMC feature computation failed: %s", exc)

        # ── Liquidity Sweep Detection ──
        try:
            if opens is not None and len(opens) >= 20:
                sweep_signals = detect_sweeps(opens, highs, lows, closes, volumes)
                if sweep_signals:
                    sweep_v, sweep_w = sweep_to_confluence_votes(sweep_signals)
                    indicators["_sweep_votes"] = sweep_v
                    indicators["_sweep_weights"] = sweep_w
                    indicators["liquidity_sweeps"] = [
                        {"type": s.sweep_type, "level": s.level_price,
                         "confidence": s.confidence, "description": s.description}
                        for s in sweep_signals[:3]
                    ]
        except Exception as exc:
            system_log.debug("Liquidity sweep detection failed: %s", exc)

        # ── Supply/Demand Zones ──
        try:
            atr_val = indicators.get("atr", 0)
            if opens is not None and len(opens) >= 20 and atr_val > 0:
                sd_zones = detect_zones(opens, highs, lows, closes, volumes, atr=atr_val)
                if sd_zones:
                    indicators["_sd_zones"] = sd_zones
                    indicators["supply_demand_zones"] = [
                        {"type": z.zone_type, "high": z.zone_high, "low": z.zone_low,
                         "strength": z.strength, "status": z.status}
                        for z in sd_zones[:5]
                    ]
        except Exception as exc:
            system_log.debug("Supply/demand zone detection failed: %s", exc)

        # ── Volatility Squeeze (detailed) ──
        try:
            squeeze_sig = detect_squeeze(closes, highs, lows)
            if squeeze_sig is not None:
                indicators["_squeeze_signal"] = squeeze_sig
                indicators["squeeze_detail"] = {
                    "is_squeezing": squeeze_sig.is_squeezing,
                    "squeeze_bars": squeeze_sig.squeeze_bars,
                    "fired": squeeze_sig.squeeze_fired,
                    "direction": squeeze_sig.fire_direction,
                    "confidence": squeeze_sig.confidence,
                }
        except Exception as exc:
            system_log.debug("Squeeze detection failed: %s", exc)

        regime = self._detect_regime(indicators, signal.symbol)

        # ── Multi-Timeframe Analysis ──
        # MTF_CONFLUENCE_ENABLED (default ON): the engine ships its cached,
        # forming-candle-cleaned 4h/1d fetches in mtf_candles — use them when
        # the explicit params weren't given. (Before this the module was dead
        # code: no caller ever supplied candles_4h/candles_1d.)
        mtf_result = None
        if CONFIG.analyzer.mtf_confluence_enabled and mtf_candles:
            if candles_4h is None:
                candles_4h = mtf_candles.get("4h")
            if candles_1d is None:
                candles_1d = mtf_candles.get("1d")
        if candles_4h or candles_1d:
            # Only feed the primary window into the "1h" slot when it actually
            # IS 1h data (or a true 1h series is available) — a 5m/4h primary
            # mislabeled as 1h would be weighted and structured as the wrong TF.
            _c1h = (mtf_candles or {}).get("1h") or (candles if timeframe == "1h" else None)
            mtf_result = self._mtf.analyze(
                candles_1h=_c1h,
                candles_4h=candles_4h,
                candles_1d=candles_1d,
            )

        # ── Smart Money Analysis ──
        smart_money_score = None
        if order_flow is not None:
            smart_money_score = self._smart_money.analyze(order_flow)

        # ── Sentiment Analysis ──
        try:
            # When enabled, refresh the EXTERNAL market-wide Fear & Greed index
            # (alternative.me) so the sentiment voter blends real crowd sentiment
            # — a contrarian signal independent of this symbol's price action —
            # instead of being purely price-derived (which echoes other voters).
            # Cached with a TTL inside the engine; fail-open (network error keeps
            # the last/None value → zero external adjustment). Default off;
            # a backtest also forces it off (today's sentiment is lookahead there).
            if CONFIG.analyzer.external_sentiment_enabled:
                try:
                    await self._sentiment.refresh_fear_greed()
                except Exception as _fg_exc:
                    system_log.debug("External Fear & Greed refresh failed: %s", _fg_exc)
            self._sentiment.update(
                symbol=signal.symbol,
                price=signal.price,
                volume=signal.volume_usd_24h or 0,
                price_change_pct=signal.change_pct_24h or 0,
            )
        except Exception as e:
            system_log.debug("Sentiment update error: %s", e)

        # ── Strategy Mode Selection ──
        mode_selection = self._strategy_selector.select(
            regime=regime,
            indicators=indicators,
            mtf_result=mtf_result,
            smart_money=smart_money_score,
        )
        strategy_mode = mode_selection.selected_mode
        mode_config = mode_selection.config

        # ── Determine strategy_type (hold duration class) early ──
        # Needed before SL/TP calculation which uses per-strategy-type multipliers.
        strategy_type = self._classify_strategy_type(
            strategy_mode, regime, strategy_mode.value,
            indicators=indicators,
            mtf_result=mtf_result,
            order_flow=order_flow,
            smart_money_score=smart_money_score,
            signal=signal,
        )

        # ── Timeframe-matched Elliott (gated, default off) ──────────────
        # Re-read the wave structure on the timeframe whose degree matches this
        # setup's strategy_type (scalp<intraday<swing<position), so a scalp sees
        # its lower-degree sub-wave and a swing its higher-degree wave -- rather
        # than every setup getting the same primary-timeframe read. Overrides the
        # elliott_* indicators BEFORE confluence voting + SL/TP use them. Fail-open.
        if CONFIG.analyzer.elliott_mtf_enabled and mtf_candles:
            try:
                _apply_timeframe_matched_elliott(indicators, strategy_type, mtf_candles)
            except Exception as exc:
                system_log.debug("Timeframe-matched Elliott skipped: %s", exc)

        # ── Cross-degree Elliott alignment (gated, default off) ─────────
        # Run the wave detectors across ALL fetched timeframes and expose the
        # degree-agreement map; _score_confluence adds one bounded vote from
        # it. Zero extra API calls (reuses mtf_candles). Fail-open.
        if CONFIG.analyzer.elliott_mtf_alignment_enabled and mtf_candles:
            try:
                _apply_mtf_elliott_alignment(indicators, mtf_candles)
            except Exception as exc:
                system_log.debug("MTF Elliott alignment skipped: %s", exc)

        # ── All-timeframes candlestick map (gated, default off) ─────────
        # Candle formations on every fetched degree (a 1d engulfing outranks
        # a 15m one); one bounded agreement vote + HTF veto input. Zero
        # extra API calls (reuses mtf_candles). Fail-open.
        if CONFIG.analyzer.candle_mtf_enabled and mtf_candles:
            try:
                _apply_mtf_candles(indicators, mtf_candles)
            except Exception as exc:
                system_log.debug("MTF candle map skipped: %s", exc)

        # ── Scalp session VWAP from 15m (gated, default ON) ─────────────
        # Rebuild the session anchor scalps read from the 15m series BEFORE
        # setup anchoring re-points "vwap" to it. Fail-open to the 1h session.
        if (CONFIG.analyzer.scalp_session_vwap_enabled and mtf_candles):
            try:
                _apply_scalp_session_vwap(indicators, strategy_type, mtf_candles)
            except Exception as exc:
                system_log.debug("Scalp session VWAP skipped: %s", exc)

        # ── Setup-matched VWAP anchoring (gated, default ON) ────────────
        # Re-point the "vwap" consumers read (confluence vote, S/R candidate,
        # reversion classifier) to the anchor whose horizon matches this setup,
        # BEFORE confluence voting + SL/TP use it. Fail-open.
        if CONFIG.analyzer.vwap_setup_anchoring_enabled:
            try:
                _apply_vwap_setup_anchoring(indicators, strategy_type)
            except Exception as exc:
                system_log.debug("VWAP setup anchoring skipped: %s", exc)

        # Phase B: capture the named per-voter breakdown alongside the score so
        # downstream recording can persist it for voter-weight learning. The
        # breakdown out-param does not affect the returned confluence value.
        # On-chain snapshot (gated): the provider is inert unless ONCHAIN_* is
        # enabled, so this await is a no-op in the default configuration; when
        # enabled it serves a 10-min cache and fails open to None.
        _onchain_snapshot = None
        try:
            from bot.core.onchain import (
                get_onchain_provider, onchain_enabled, onchain_flow_enabled)
            if onchain_enabled() or onchain_flow_enabled():
                _onchain_snapshot = await get_onchain_provider().fetch(
                    str(signal.symbol).split("/")[0])
        except Exception as _oc_exc:
            system_log.debug("On-chain snapshot skipped: %s", _oc_exc)

        # Cross-asset context (gated): the dark voter's data source. Inert
        # unless CROSS_ASSET_VOTER_ENABLED is flipped; the tracker's own
        # cache makes get_context() cheap. Fails open to None.
        _ca_context = None
        try:
            if getattr(CONFIG.analyzer, "cross_asset_voter_enabled", False):
                _cat = getattr(self, "cross_asset_tracker", None)
                if _cat is not None:
                    _ca_context = _cat.get_context()
        except Exception as _ca_exc:
            system_log.debug("Cross-asset context skipped: %s", _ca_exc)

        _confluence_votes: list = []
        # Voter de-correlation: history of the bars BEFORE this one (the
        # current bar is recorded after scoring, so it never correlates with
        # itself). Only touched when the family-cap flag is on.
        _vh_key = (str(signal.symbol), str(timeframe))
        _vh_series = None
        if (CONFIG.confluence.family_cap_enabled
                and CONFIG.confluence.voter_decorrelation_enabled):
            try:
                _vh_series = self._voter_vote_history.series(_vh_key)
            except Exception as _vh_exc:
                system_log.debug("Voter history read skipped: %s",
                                 type(_vh_exc).__name__)
        confluence = self._score_confluence(
            indicators, regime, signal,
            order_flow=order_flow,
            mtf_result=mtf_result,
            smart_money_score=smart_money_score,
            mode_config=mode_config,
            sentiment_engine=self._sentiment,
            strategy_type=strategy_type,
            breakdown=_confluence_votes,
            onchain_snapshot=_onchain_snapshot,
            cross_asset_context=_ca_context,
            voter_history=_vh_series,
        )
        if (CONFIG.confluence.family_cap_enabled
                and CONFIG.confluence.voter_decorrelation_enabled
                and _confluence_votes):
            try:
                _bar = candles[-1][0] if candles and candles[-1] else None
                _agg: dict[str, list[float]] = {}
                for _n, _v, _w in _confluence_votes:
                    _agg.setdefault(_n, []).append(_v)
                self._voter_vote_history.record(
                    _vh_key, {n: sum(vs) / len(vs) for n, vs in _agg.items()},
                    bar_key=_bar)
            except Exception as _vh_exc:
                system_log.debug("Voter history record skipped: %s",
                                 type(_vh_exc).__name__)
        # Voter-grounded thesis (audit UX item): expose the top signed votes
        # to the LLM prompt so the narrative cites the actual electorate that
        # drove the score instead of re-deriving (or inventing) its own read.
        if _confluence_votes:
            indicators["_top_votes"] = sorted(
                ((n, v, w) for n, v, w in _confluence_votes if abs(v * w) > 1e-9),
                key=lambda t: abs(t[1] * t[2]), reverse=True)[:6]

        indicators["regime"] = regime.value
        indicators["confluence"] = confluence

        # Seasonality CONTEXT — observation only, never a vote.
        #
        # Deliberately NOT gated behind a flag, unlike the cross-asset block
        # above. That one is gated because it feeds a voter, and its own
        # comment records the cost: "the dark voter's data source", inert and
        # therefore unexercised. Gating an observation that decides nothing
        # would recreate exactly the darkness this wiring exists to end —
        # bot/core/seasonality.py had no caller and no test at all.
        #
        # It changes no score: `confluence` is already computed above and is
        # not revisited. The candles are the ones analyse already holds, so
        # this adds no fetch, and `as_of` keeps it deterministic under test.
        # Fails open to absent — a context that cannot be computed is left out
        # rather than filled in.
        try:
            from bot.core.seasonality import analyze_seasonality
            _seas = analyze_seasonality(candles, as_of)
            if _seas is not None:
                indicators["seasonality"] = _seas
        except Exception as _seas_exc:
            system_log.debug("Seasonality context skipped: %s", _seas_exc)

        # Spot-perp BASIS and VALUATION context — observation only, no vote.
        #
        # Same contract as seasonality above: computed, attached, and never
        # revisited by `confluence`, which is already decided. Unlike
        # seasonality these cost network calls, so the ENGINE fetches them —
        # concurrently, in the same gather as OHLCV and order flow, behind
        # their own TTL caches — and injects the result. That is the
        # `order_flow` pattern, and it keeps the analyzer free of I/O.
        #
        # Absent stays absent. `None` reaches here whenever the venue could not
        # be read, the symbol has no perp listed, or CoinGecko does not map the
        # asset (28 symbols do), and the block is simply left out rather than
        # filled with a zero — which is precisely how both of these modules
        # came to be defective while nothing called them.
        if basis is not None:
            try:
                indicators["basis"] = {
                    "basis_pct": basis.basis_pct,
                    "sentiment": basis.sentiment,
                    "extreme": basis.extreme,
                    "stale": basis.stale,
                }
            except Exception as _b_exc:
                system_log.debug("Basis context skipped: %s", _b_exc)

        if market_cap is not None:
            try:
                # Only the fields that were actually read. A None here means
                # CoinGecko did not report it — an unreadable FDV used to
                # arrive as fdv_mcap_ratio 0.0, the safest possible number on
                # a field documented ">2.0 = high inflation risk".
                _mc = {
                    k: v for k, v in (
                        ("cap_tier", market_cap.cap_tier),
                        ("market_cap_usd", market_cap.market_cap_usd),
                        ("fdv_mcap_ratio", market_cap.fdv_mcap_ratio),
                        ("supply_ratio", market_cap.supply_ratio),
                        ("stale", market_cap.stale),
                    ) if v is not None
                }
                if _mc:
                    indicators["market_cap"] = _mc
            except Exception as _mc_exc:
                system_log.debug("Market cap context skipped: %s", _mc_exc)

        # SIGNAL QUALITY: multi-timeframe SMA50 trend alignment
        sma50 = float(np.mean(closes[-CONFIG.analyzer.sma_period:])) if len(closes) >= CONFIG.analyzer.sma_period else None
        if sma50 is not None:
            indicators["sma50"] = record_level(sma50)

        _thesis_why: dict = {}
        thesis = await self._llm_thesis(signal, indicators, order_flow=order_flow, is_admin=is_admin, user_id=user_id, user_tier=user_tier, as_of=as_of, background=background, why=_thesis_why)

        if thesis is None:
            # TWO FACTS, NOT ONE. "Ambiguous signal" was written for every
            # missing thesis, including a model reply nobody could read, and
            # the /analyze card printed it beside a 72% confluence.
            _stage, _reason = no_thesis_reason(_thesis_why)
            self._record_no_trade(
                signal.symbol, _stage, _reason,
                regime=regime.value, confluence=round(confluence, 3),
                source=_stage)
            return None

        # C-07 SAFETY: reject if LLM/rule thesis returned without a valid direction.
        # This guards against any path that returns a thesis dict with direction=None.
        if thesis.get("direction") not in ("LONG", "SHORT"):
            audit(trade_log,
                  f"Thesis has invalid direction={thesis.get('direction')!r}, blocking trade",
                  action="analyze", result="INVALID_DIRECTION",
                  data={"symbol": signal.symbol})
            self._record_no_trade(
                signal.symbol, "thesis",
                thesis.get("reasoning") or "thesis returned no valid direction")
            return None

        direction = Direction.LONG if thesis["direction"] == "LONG" else Direction.SHORT

        # SIGNAL QUALITY: ADX regime-aligned trading filter
        # Counter-trend trades are dangerous -- apply heavy penalty.
        # RANGE/CHOP: allow with confidence penalty instead of auto-skip.
        regime_confidence_penalty = 0.0
        regime_sl_override = None
        regime_tp_override = None
        counter_trend_penalty = 1.0

        if regime == Regime.TREND_UP and direction == Direction.SHORT:
            audit(trade_log, "Regime filter: TREND_UP but SHORT signal -- heavy penalty",
                  action="analyze", result="PENALTY",
                  data={"symbol": signal.symbol, "regime": regime.value})
            counter_trend_penalty = 0.5  # Heavy penalty for counter-trend
        if regime == Regime.TREND_DOWN and direction == Direction.LONG:
            audit(trade_log, "Regime filter: TREND_DOWN but LONG signal -- heavy penalty",
                  action="analyze", result="PENALTY",
                  data={"symbol": signal.symbol, "regime": regime.value})
            counter_trend_penalty = 0.5  # Heavy penalty for counter-trend
        if regime == Regime.EXPANSION:
            # EXPANSION: volatility breakout from compression. Boost confidence
            # slightly — these are the highest-probability setups.
            regime_confidence_penalty = -0.05  # negative = bonus
            audit(trade_log, "Regime: EXPANSION -- volatility breakout, confidence boost",
                  action="analyze", result="BOOST",
                  data={"symbol": signal.symbol, "regime": regime.value})
        elif regime == Regime.RANGE:
            # RANGE: needs high raw confluence (0.70+) to survive after penalty
            regime_confidence_penalty = CONFIG.analyzer.range_confidence_penalty
            regime_sl_override = CONFIG.analyzer.range_sl_mult
            regime_tp_override = CONFIG.analyzer.range_tp_mult
            audit(trade_log, "Regime: RANGE -- applying penalty",
                  action="analyze", result="PENALTY",
                  data={"symbol": signal.symbol, "regime": regime.value,
                        "penalty": regime_confidence_penalty})
        elif regime == Regime.CHOP:
            # CHOP: needs very high raw confluence (0.75+) to survive after penalty
            regime_confidence_penalty = CONFIG.analyzer.chop_confidence_penalty
            regime_sl_override = CONFIG.analyzer.chop_sl_mult
            regime_tp_override = CONFIG.analyzer.chop_tp_mult
            audit(trade_log, "Regime: CHOP -- applying penalty",
                  action="analyze", result="PENALTY",
                  data={"symbol": signal.symbol, "regime": regime.value,
                        "penalty": regime_confidence_penalty})

        # Regime HARD gates (default ON). The penalties above SOFTEN
        # the lowest-edge regimes; with the flag ON, the worst become hard
        # no-trades — chop has no directional edge, and a counter-trend entry
        # into a strong trend is where drawdowns cluster. Setting it OFF
        # restores the soft-penalty behaviour byte-for-byte.
        if CONFIG.analyzer.regime_hard_gates_enabled:
            _adx = float(indicators.get("adx", 0) or 0)
            _gate_reason = self._regime_hard_gate_reason(regime, direction, _adx)
            if _gate_reason:
                self._record_no_trade(
                    signal.symbol, "regime_hard_gate", _gate_reason,
                    regime=regime.value, direction=direction.value,
                    adx=round(_adx, 1))
                audit(trade_log,
                      f"Regime hard gate: {signal.symbol} skipped — {_gate_reason}",
                      action="analyze", result="REJECTED_REGIME_GATE",
                      data={"symbol": signal.symbol, "regime": regime.value,
                            "direction": direction.value, "adx": round(_adx, 1)})
                return None

        # ── LLM direction guard (gated, default ON; audit fix #1) ──────────
        # The thesis (LLM) picks the direction, but the deterministic voters
        # are the decider of record: when the confluence score CLEARLY opposes
        # the thesis direction (0.5 = neutral; >0.5 bullish, <0.5 bearish), the
        # LLM does not get to overrule them unchecked. Opposition beyond the
        # veto margin rejects the idea; beyond the haircut margin it halves the
        # thesis confidence before blending. Rule-engine theses derive their
        # direction FROM confluence and can never trip this guard.
        if CONFIG.analyzer.llm_direction_guard_enabled:
            _guard = self._direction_guard_action(
                direction, confluence,
                CONFIG.analyzer.llm_direction_haircut_margin,
                CONFIG.analyzer.llm_direction_veto_margin)
            if _guard == "veto":
                self._record_no_trade(
                    signal.symbol, "llm_direction_guard",
                    "thesis direction opposes strong deterministic consensus",
                    direction=direction.value, confluence=round(confluence, 4))
                audit(trade_log,
                      f"LLM direction guard: {signal.symbol} {direction.value} vetoed — "
                      f"confluence {confluence:.2f} opposes",
                      action="analyze", result="REJECTED_DIRECTION_GUARD",
                      data={"symbol": signal.symbol, "direction": direction.value,
                            "confluence": round(confluence, 4)})
                return None
            if _guard == "haircut":
                counter_trend_penalty = min(counter_trend_penalty, 0.5)
                audit(trade_log,
                      f"LLM direction guard: {signal.symbol} {direction.value} haircut — "
                      f"confluence {confluence:.2f} leans against",
                      action="analyze", result="PENALTY",
                      data={"symbol": signal.symbol, "direction": direction.value,
                            "confluence": round(confluence, 4)})

        confidence = max(0.0, min(1.0, thesis.get("confidence", 0.0))) * counter_trend_penalty
        # C2-20 FIX: Cap combined penalty — confidence never drops below 25% of raw.
        # Without this, counter_trend (0.5x) + regime_penalty (-0.15) = ~70-80% total
        # reduction, eliminating legitimate mean-reversion setups entirely.

        # Blend LLM/rule-based confidence with confluence score. The weights are
        # capped if the uncalibrated-LLM guard is active (see _blend_weights).
        _llm_w, _conf_w = self._blend_weights()
        # Orient confluence to the trade direction before blending. `confluence`
        # is a bullishness score (0.5 neutral, >0.5 long, <0.5 short); blending it
        # RAW treated a strongly-confirmed SHORT (a low value) as weak, so shorts
        # were systematically under-scored/suppressed and longs over-credited. For
        # a SHORT the confirming strength is (1 - confluence). Honest 6-fold
        # walk-forward A/B: mean OOS -1.48% -> -1.12%, better on 4/6 folds, worse
        # on none.
        conf_term = confluence if direction == Direction.LONG else 1.0 - confluence
        blended_confidence = confidence * _llm_w + conf_term * _conf_w

        # ── LLM Calibration Log ──────────────────────────────────────
        # Captures raw LLM confidence vs confluence BEFORE any post-blend
        # adjustments.  Enables offline calibration study: correlation,
        # direction agreement, precision/recall at thresholds per model.
        # LIVE ONLY: backtest replays (as_of set) must not append thousands
        # of rule-engine rows to the operator's calibration study file.
        if as_of is None:
            try:
                _cal_entry = {
                    "ts": datetime.now(UTC).isoformat(),
                    "symbol": signal.symbol,
                    **_calibration_llm_fields(thesis),
                    "confluence_score": round(confluence, 4),
                    "confluence_direction": "LONG" if confluence > 0.55 else ("SHORT" if confluence < 0.45 else "NEUTRAL"),
                    "blended_confidence": round(blended_confidence, 4),
                    "regime": regime.value,
                    "strategy_type": strategy_type,
                    "counter_trend_penalty": counter_trend_penalty,
                }
                import json as _json_cal
                _cal_path = Path(__file__).resolve().parent.parent.parent / "data" / "learning" / "llm_calibration.jsonl"
                _cal_path.parent.mkdir(parents=True, exist_ok=True)
                with open(_cal_path, "a") as _f:
                    _f.write(_json_cal.dumps(_cal_entry) + "\n")
            except Exception as _cal_exc:
                logger.debug("LLM calibration log error: %s", _cal_exc)

        # SIGNAL QUALITY: multi-timeframe confirmation via SMA50
        # Acts as a proxy for higher-timeframe trend alignment on 1H data
        if sma50 is not None:
            if signal.price > sma50 and direction == Direction.LONG:
                blended_confidence += CONFIG.analyzer.trend_alignment_bonus   # aligned with uptrend
            elif signal.price < sma50 and direction == Direction.SHORT:
                blended_confidence += CONFIG.analyzer.trend_alignment_bonus   # aligned with downtrend
            elif signal.price > sma50 and direction == Direction.SHORT:
                blended_confidence -= CONFIG.analyzer.trend_misalignment_penalty   # counter-trend SHORT
            elif signal.price < sma50 and direction == Direction.LONG:
                blended_confidence -= CONFIG.analyzer.trend_misalignment_penalty   # counter-trend LONG

        # STRATEGY: volume confirmation for direction alignment
        # Per-strategy-type volume bonus (scalps benefit most from volume spikes)
        vol_bonus = CONFIG.strategy_types.get_volume_bonus(strategy_type)
        if signal.volume_spike:
            # A BINARY ON A VALUE WITH THREE STATES. `signal.change_pct_24h > 0`
            # is False for "fell" AND for 0 — and 0 is what this field holds
            # both when the market is genuinely flat and when the exchange sent
            # no `percentage` at all. So an ABSENT 24h change handed every
            # SHORT +vol_bonus under the label "volume confirms direction" and
            # docked every LONG the same amount, on a number nobody measured,
            # into the confidence that `min_confidence` gates trades on.
            #
            # Flat and absent get the same treatment because for a DIRECTION
            # question they mean the same thing: the spike confirms nothing.
            # Volume with no move is not agreement with either side.
            _chg = signal.change_pct_24h or 0.0
            if _chg != 0.0:
                price_moving_up = _chg > 0
                if (price_moving_up and direction == Direction.LONG) or \
                   (not price_moving_up and direction == Direction.SHORT):
                    blended_confidence += vol_bonus  # volume confirms direction
                else:
                    blended_confidence -= vol_bonus  # volume contradicts direction

        # IMPROVEMENT #2: order-flow opposition guard.
        # Microstructure (book imbalance, CVD trend, CVD-price divergence) is
        # the fastest read on real positioning. If it strongly OPPOSES the
        # chosen direction we cut confidence — and veto outright when the
        # opposition is severe and well-evidenced. This only reduces confidence
        # or skips; it never raises it, so it can't manufacture a trade.
        try:
            opposition, of_conf, of_bias = self._order_flow_opposition(order_flow, direction)
            if opposition > 0.0:
                if opposition >= 0.7 and of_conf >= 0.5:
                    audit(trade_log,
                          "Order-flow veto: microstructure strongly opposes direction",
                          action="analyze", result="SKIP",
                          data={"symbol": signal.symbol,
                                "direction": direction.value,
                                "of_bias": round(of_bias, 3),
                                "of_confidence": round(of_conf, 3)})
                    self._record_no_trade(
                        signal.symbol, "order_flow_veto",
                        f"Order-flow veto: microstructure opposes {direction.value}",
                        regime=regime.value, confluence=round(confluence, 3),
                        direction=direction.value, source="order_flow_veto")
                    return None
                blended_confidence -= 0.15 * opposition * of_conf
        except Exception as _of_exc:
            logger.warning("Order-flow opposition calc failed for %s: %s", signal.symbol, _of_exc)

        # ── Funding-contrarian tilt (default off) ──
        try:
            if order_flow is not None and hasattr(order_flow, 'funding_rate'):
                _tilt, _tilt_note = funding_contrarian_adjustment(
                    order_flow.funding_rate, direction)
                if _tilt_note:
                    blended_confidence += _tilt
                    indicators["funding_arb"] = _tilt_note
        except Exception as _fr_exc:
            logger.warning("Funding rate arb filter failed for %s: %s", signal.symbol, _fr_exc)

        # ── Funding carry-cost awareness (gated) ─────────────────────────────
        # funding_arb above rewards/penalises the INSTANTANEOUS funding direction;
        # this adds the missing dimension — the carry COST a trade would PAY over
        # its expected hold (a swing pays many funding intervals, a scalp ~none).
        # Bounded, only ever REDUCES confidence, fail-open, default ON.
        try:
            if (CONFIG.analyzer.funding_cost_aware_enabled
                    and order_flow is not None and hasattr(order_flow, "funding_rate")):
                from bot.core.funding import funding_cost_haircut
                _hair = funding_cost_haircut(order_flow.funding_rate, direction.value, strategy_type)
                if _hair < 0.0:
                    blended_confidence += _hair
        except Exception as _fc_exc:
            logger.debug("Funding cost-aware haircut skipped for %s: %s", signal.symbol, _fc_exc)

        # Smart-money direct confidence boost. Off unless
        # SMART_MONEY_BOOST_ENABLED: the confluence voter already counts
        # this flow, and the direct nudge double-counts it.
        if smart_money_score is not None:
            _sm_delta = smart_money_direct_adjustment(
                getattr(smart_money_score, "composite_score", 0.0), direction)
            if _sm_delta:
                blended_confidence += _sm_delta

        # Data-quality penalty (audit fix #10): a thin (<50 bar) window lacks
        # the SMA-50 trend check, vwap_50 anchor and full fib window — the
        # signal has structurally less confirmation, so it needs a bounded
        # confidence haircut instead of passing as a fully-confirmed setup.
        if (CONFIG.analyzer.data_quality_penalty_enabled
                and indicators.get("data_thin")):
            blended_confidence -= CONFIG.analyzer.data_thin_penalty
            audit(trade_log, "Data-quality penalty: thin window",
                  action="analyze", result="PENALTY",
                  data={"symbol": signal.symbol,
                        "bars": indicators.get("data_bars"),
                        "penalty": CONFIG.analyzer.data_thin_penalty})

        blended_confidence = round(max(0.0, min(1.0, blended_confidence)), 2)

        # Apply regime penalty (RANGE: -0.10, CHOP: -0.15, else: 0)
        # C2-20 FIX: Ensure combined penalties don't reduce below 25% of original.
        # H-14 FIX: Use blended_confidence (after counter-trend but before regime
        # penalty) as the floor base, not raw_confidence from the LLM.
        min_floor = blended_confidence * 0.25
        blended_confidence = round(max(min_floor, blended_confidence - regime_confidence_penalty), 2)

        # Session-aware confidence adjustment: reduce confidence in
        # low-liquidity sessions (Asian, late NY), boost during peak overlap.
        try:
            from bot.core.session_aware import get_current_session
            # as_of lets the backtest pass the simulated bar time so session
            # adjustments are causal and reproducible; live passes None → now.
            session = get_current_session(now=as_of)
            if session.confidence_adjustment != 0:
                blended_confidence = round(
                    max(min_floor, blended_confidence + session.confidence_adjustment), 2)
        except Exception as _sp_exc:
            note_signal_path_error("analyzer.session_adjustment", _sp_exc)

        # Definitive final clamp. The line-761 clamp is undone by later additive
        # adjustments — notably the session boost above (+confidence_adjustment),
        # which is floored at min_floor but NOT capped at 1.0. An un-capped value
        # (e.g. 1.01) trips TradeIdea's `confidence <= 1` pydantic validator and
        # aborts the whole analysis. Clamp once here so every downstream use (the
        # min_conf gate and both TradeIdea constructions) sees a valid [0,1]
        # confidence. The lower bound never binds (the floors keep it ≥ 0).
        blended_confidence = max(0.0, min(1.0, blended_confidence))

        # #35: snapshot the blended confidence the calibrator is APPLIED to, BEFORE
        # the calibration remap and the setup-expectancy nudge below mutate it. The
        # decision record persists this exact value so the calibrator trains on the
        # same field it remaps (otherwise it fits post-adjustment confidence and
        # applies the curve to this pre-adjustment value — a systematic mismatch).
        _blended_confidence_raw = blended_confidence

        # ── Confidence calibration (Phase A) ─────────────────────────────────
        # Remap the final confidence through a reliability curve fitted from the
        # bot's own closed-trade history, so the number reflects realized win
        # rate. Fail-open: any error leaves confidence untouched. When the flag
        # is OFF we still compute the would-be value and log the delta (shadow
        # mode) so its effect can be observed before it is ever applied.
        try:
            _cal = self._get_calibrator()
            if _cal is not None and _cal.is_ready():
                _calibrated = round(_cal.calibrate(blended_confidence), 2)
                if CONFIG.analyzer.confidence_calibration_enabled:
                    if _calibrated != blended_confidence:
                        audit(trade_log,
                              f"Confidence calibrated {blended_confidence:.2f} -> {_calibrated:.2f}",
                              action="confidence_calibration", result="APPLIED",
                              data={"symbol": signal.symbol, "raw": blended_confidence,
                                    "calibrated": _calibrated})
                    blended_confidence = _calibrated
                elif _calibrated != blended_confidence:
                    # #36: shadow mode exists to be OBSERVED before enabling, but
                    # the delta went to DEBUG (no handler) → invisible. Emit it on
                    # the same visible audit channel as the APPLIED path.
                    audit(trade_log,
                          f"Confidence calibration SHADOW {blended_confidence:.2f} -> would={_calibrated:.2f}",
                          action="confidence_calibration", result="SHADOW",
                          data={"symbol": signal.symbol, "raw": blended_confidence,
                                "would": _calibrated})
        except Exception as _cal_exc:
            logger.debug("Confidence calibration skipped: %s", _cal_exc)

        # ── Per-setup expectancy nudge (Phase C) ─────────────────────────────
        # Shade confidence by this setup's own track record (symbol + regime +
        # direction win rate from completed trades), or — when that symbol has
        # no record and backoff is enabled — by the regime/direction tier.
        # Small, bounded, and shrunk by sample count, so it can only nudge,
        # never dominate. Fail-open.
        #
        # SETUP_EXPECTANCY_ENABLED is off by default (signal-side review
        # 2026-10-24). The nudge is computed and logged either way, and it
        # is applied only when the flag is set.
        try:
            from bot.learning.setup_expectancy import get_setup_expectancy
            _exp = get_setup_expectancy()
            if _exp is not None and _exp.is_ready():
                _n = _exp.nudge_for(signal.symbol, regime.value, direction.value)
                _nudge = _n.value
                if _nudge != 0.0:
                    # A COARSE TIER IS A WIDER CLAIM, so it carries its own
                    # switch: applying "longs in RANGE have won 58%" to a symbol
                    # with no history of its own is not what "this setup's own
                    # track record" means, and it should be read in shadow first.
                    from bot.learning.setup_expectancy import may_apply
                    if may_apply(
                            _n,
                            enabled=CONFIG.analyzer.setup_expectancy_enabled,
                            backoff_enabled=getattr(
                                CONFIG.analyzer,
                                "setup_expectancy_backoff_enabled", False)):
                        _before = blended_confidence
                        blended_confidence = round(
                            max(0.0, min(1.0, blended_confidence + _nudge)), 2)
                        audit(trade_log,
                              f"Setup expectancy nudge {_before:.2f} -> {blended_confidence:.2f}",
                              action="setup_expectancy", result="APPLIED",
                              # THE TIER RIDES ON THE RECORD. "+0.03 on SOL" is
                              # a different fact depending on whether 14 SOL
                              # trades said so or 14 longs-in-RANGE did, and the
                              # audit line is where that is reconstructed later.
                              data={"symbol": signal.symbol, "regime": regime.value,
                                    "direction": direction.value, "nudge": round(_nudge, 4),
                                    "tier": _n.tier, "tier_n": _n.n})
                    else:
                        # #36: surface the would-be nudge on the visible audit
                        # channel (was DEBUG → invisible) so shadow mode can be
                        # evaluated before the flag is enabled. Reached for TWO
                        # reasons now — the whole feature off, or a coarse tier
                        # whose own switch is off — and `tier` below says which.
                        audit(trade_log,
                              f"Setup expectancy SHADOW nudge would={_nudge:+.3f} on {blended_confidence:.2f}",
                              action="setup_expectancy", result="SHADOW",
                              data={"symbol": signal.symbol, "regime": regime.value,
                                    "direction": direction.value, "nudge": round(_nudge, 4),
                                    "tier": _n.tier, "tier_n": _n.n})
                elif _n.withheld_net is not None:
                    # A win count said "up" over a record that lost money per
                    # trade; the boost is withheld and said so here, where it
                    # would otherwise simply not appear.
                    audit(trade_log,
                          f"Setup expectancy up-nudge WITHHELD: the {_n.tier} record "
                          f"lost {_n.withheld_net:+.2f} per trade",
                          action="setup_expectancy", result="WITHHELD",
                          data={"symbol": signal.symbol, "regime": regime.value,
                                "direction": direction.value,
                                "net_per_trade": round(_n.withheld_net, 4),
                                "tier": _n.tier, "tier_n": _n.n})
        except Exception as _exp_exc:
            logger.debug("Setup expectancy skipped: %s", _exp_exc)

        # SIGNAL QUALITY: threshold at min_confidence (matches config)
        # RANGE/CHOP trades need high raw confluence to survive after penalty
        # Per-strategy-type confidence threshold, RAISED (never lowered) by
        # the selected strategy mode's own bar — a BREAKOUT setup demands
        # 0.65, a LIQUIDITY_SWEEP 0.68 (these per-mode bars were dead fields
        # until the signal-stack audit).
        min_conf = CONFIG.strategy_types.get_min_confidence(strategy_type)
        # The mode floor applies only to SPECIFIC setup modes (BREAKOUT 0.65,
        # LIQUIDITY_SWEEP 0.68...) — a breakout that can't clear a breakout
        # bar isn't one. CONSERVATIVE is the uncertain-regime catch-all that
        # most scans land in; applying its 0.65 raised the effective global
        # gate from 0.55 for nearly every idea and collapsed trade flow
        # (measured: 44 -> 10 trades, +3.66% -> -0.20%).
        if (CONFIG.analyzer.mode_min_confidence_enabled
                and mode_config is not None
                and getattr(getattr(mode_config, "mode", None), "value", "")
                not in ("", "CONSERVATIVE")):
            min_conf = max(min_conf, getattr(mode_config, "min_confidence", 0.0))
        # Change 1: compare on raw scale. By this point blended_confidence has
        # been overwritten with the calibrated value (ceiling ~0.56); the floor
        # (min_conf) lives on the raw scale. Use _blended_confidence_raw, set
        # just before the calibration block at :1695.
        _conf_for_floor = _blended_confidence_raw
        if _conf_for_floor < min_conf:
            thesis_src = thesis.get("source", "unknown")
            self._last_rejection_diag = {"at": time.time(),
                "symbol": signal.symbol,
                "regime": regime.value,
                "confluence": round(confluence, 3),
                "direction": direction.value,
                "raw_confidence": round(confidence, 3),
                "blended": round(blended_confidence, 3),
                "threshold": min_conf,
                "min_confidence_used": min_conf,
                "strategy_type": strategy_type,
                "regime_penalty": round(regime_confidence_penalty, 3),
                "counter_trend_penalty": round(counter_trend_penalty, 3),
                "source": thesis_src,
                "reason": (
                    f"Score {_conf_for_floor:.0%} < {min_conf:.0%} threshold"
                    + (f" (regime {regime.value} penalty -{regime_confidence_penalty:.0%})" if regime_confidence_penalty > 0 else "")
                    + (" (counter-trend penalty)" if counter_trend_penalty < 1.0 else "")
                ),
            }
            audit(trade_log, "Low blended confidence -- skipping",
                  action="analyze", result="SKIP",
                  data={"symbol": signal.symbol, "raw_conf": confidence,
                        "confluence": confluence, "blended": blended_confidence})
            self._record_no_trade(
                signal.symbol, "confidence",
                self._last_rejection_diag.get("reason", "below threshold")
                if self._last_rejection_diag else "below threshold",
                blended=round(blended_confidence, 3), threshold=min_conf)
            return None

        entry = signal.price
        # `dict.get` fires its default for an absent KEY and not for a
        # present 0.0, and a recorded 0.0 is what every other reader in
        # this tree documents as "no ATR on record" -- so this line read
        # it as a measured zero and built `stop_loss == entry`.
        _atr_read = atr_on_record(indicators.get("atr"))
        atr = entry * 0.02 if _atr_read is None else _atr_read

        # ── Smart limit entry detection ──
        # If price is extended from a key level, suggest a limit order at a
        # better entry (pullback to support for longs, resistance for shorts).
        # Only when CONFIG.limit_orders.enabled is True.
        order_type = CONFIG.limit_orders.default_order_type if CONFIG.limit_orders.enabled else "market"
        limit_entry = None
        if CONFIG.limit_orders.enabled:
            limit_entry = _compute_limit_entry(
                entry, atr, direction, indicators, closes
            )
            # If no pullback level found but default is "limit", use a small
            # offset (0.1 ATR) from market price to get price improvement
            if limit_entry is None and order_type == "limit":
                offset = 0.1 * atr
                if direction == Direction.LONG:
                    limit_entry = record_level(entry - offset, 8)
                else:
                    limit_entry = record_level(entry + offset, 8)

        # STRATEGY: adaptive ATR multipliers based on volatility regime.
        # SL/TP baselines come from CONFIG.strategy_types (per scalp/intraday/
        # swing/position); volatility/regime can override, then level-aware
        # snapping refines. (Strategy MODES do not set SL/TP — their live
        # knobs are confluence_boost and min_confidence.)
        # Compute normalized volatility: ATR as a percentage of price
        vol_ratio = atr / entry if entry > 0 else 0.02

        # Start with per-strategy-type defaults from config
        # These are the primary SL/TP settings based on trade duration
        st_cfg = CONFIG.strategy_types
        sl_mult = st_cfg.get_sl_mult(strategy_type)
        tp_mult = st_cfg.get_tp_mult(strategy_type)

        # REGIME-SPECIFIC SL/TP: volatility overrides take priority
        # Only widen for high vol or tighten for low vol — don't narrow
        # a swing trade's stops below the strategy-type minimum
        if vol_ratio > CONFIG.analyzer.high_vol_threshold:
            # High volatility: use the wider of strategy-type or high-vol setting
            sl_mult = max(sl_mult, CONFIG.analyzer.high_vol_sl_mult)
            tp_mult = max(tp_mult, CONFIG.analyzer.high_vol_tp_mult)
        elif vol_ratio < CONFIG.analyzer.low_vol_threshold:
            # Low volatility: use strategy-type setting (already tuned for duration)
            pass  # keep strategy_type defaults
        elif regime_sl_override is not None and regime_tp_override is not None:
            # RANGE/CHOP regime: only tighten if it's a scalp/intraday trade
            if strategy_type in ("scalp", "intraday"):
                sl_mult, tp_mult = regime_sl_override, regime_tp_override

        stop_loss = entry - sl_mult * atr if direction == Direction.LONG else entry + sl_mult * atr
        take_profit = entry + tp_mult * atr if direction == Direction.LONG else entry - tp_mult * atr

        # The market the analysis was made at, kept before a limit entry moves
        # `entry` away from it (TradeIdea.market_at_signal).
        market_at_signal = entry

        # Apply limit entry if a better price was found
        if limit_entry is not None and limit_entry != entry:
            # Shift SL/TP by the same offset so R:R stays the same
            entry_shift = limit_entry - entry
            entry = limit_entry
            stop_loss = stop_loss + entry_shift
            take_profit = take_profit + entry_shift
            order_type = "limit"

        # ── Wave-anchored SL/TP from Elliott Fib projections (gated, default off) ──
        # Tighten the stop to the wave-invalidation level and extend the target
        # to the projected wave objective. Only ever reduces risk / increases
        # reward; never loosens the stop. Applied on absolute levels after the
        # limit-entry shift so the invalidation isn't distorted. Disabled → no-op.
        if CONFIG.analyzer.elliott_fib_targets_enabled:
            try:
                stop_loss, take_profit = _apply_elliott_wave_targets(
                    direction, entry, stop_loss, take_profit, indicators)
            except Exception as exc:
                system_log.debug("Elliott wave-target anchoring skipped: %s", exc)

        # ── Level-aware SL/TP (gated, default ON) ────────────────────
        # Snap the ATR stop just beyond real structure (tighten-only) and
        # clip the target inside an opposing wall — a stop one tick above a
        # triple-tested wick low is the sweep magnet the bot's own liquidity
        # module models, and a TP just past resistance never fills. Applied
        # after the Elliott anchoring on absolute levels; the leverage
        # margin-risk cap below still runs after and only tightens further.
        if CONFIG.analyzer.level_aware_sltp_enabled and atr > 0:
            try:
                from bot.core.levels import gather_levels, snap_sl_tp
                # Feed the bot's own derived objectives into the level map
                # (audit upgrade): fib retracements of the dominant leg and
                # the Elliott impulse's projected targets are real magnets —
                # the SL/TP snap should know about them.
                _extras = []
                for _fk in ("fib_382", "fib_500", "fib_618"):
                    _fv = indicators.get(_fk)
                    if _fv:
                        _extras.append((float(_fv), "fib"))
                _imp = indicators.get("elliott_impulse")
                if _imp:
                    try:
                        from bot.core.elliott import project_targets
                        _t = project_targets(_imp) or {}
                        for _tk in ("tp1", "tp2"):
                            if _t.get(_tk):
                                _extras.append((float(_t[_tk]), "ew_target"))
                    except Exception as _sp_exc:
                        note_signal_path_error("analyzer.elliott_tp_extras", _sp_exc)
                # Pattern price objectives (dark flag — tuning audit): the
                # fib-extension ladder, harmonic D PRZ and Wyckoff phase
                # extremes were computed and DISCARDED. ON feeds these
                # already-computed prices into the same snap map (tagged
                # 'pattern_target'); snap_sl_tp remains tighten/clip-only.
                if getattr(CONFIG.analyzer, "pattern_target_levels_enabled", False):
                    _PT_KEYS = ("ext_1.272", "ext_1.618", "D",
                                "spring_low", "utad_high", "neckline")
                    for _pk in ("fib_extensions", "harmonic_pattern",
                                "wyckoff_pattern", "chart_patterns_geo"):
                        _pv = indicators.get(_pk)
                        _plist = _pv if isinstance(_pv, list) else ([_pv] if _pv else [])
                        for _pp in _plist:
                            _kl = (_pp or {}).get("key_levels") or {}
                            for _lk in _PT_KEYS:
                                _lv = _kl.get(_lk)
                                if isinstance(_lv, bool) or not isinstance(_lv, (int, float)):
                                    continue
                                if _lv > 0:
                                    _extras.append((float(_lv), "pattern_target"))
                _lvls = gather_levels(
                    highs, lows, closes, atr,
                    times=times,
                    vp=indicators.get("volume_profile"),
                    extra_levels=_extras)
                _sl2, _tp2, _note = snap_sl_tp(
                    direction.value, entry, stop_loss, take_profit, _lvls, atr)
                if _note:
                    stop_loss, take_profit = _sl2, _tp2
                    indicators["level_snap"] = _note
            except Exception as exc:
                system_log.debug("Level-aware SL/TP skipped: %s", exc)

        # A LEVEL AT OR BELOW ZERO IS REFUSED, NOT FLOORED. Extreme ATR (about
        # 40% of price at the default stop multiple) puts a LONG's stop or a
        # SHORT's target at or below zero. It used to be moved to 1% of entry:
        # a stop 99% below the entry, or a target 99% below it -- a level no
        # analysis chose, on the idea's card and sized at the risk gate as if
        # it had. There is no honest level to offer, so there is no idea.
        if ((direction == Direction.LONG and stop_loss <= 0)
                or (direction == Direction.SHORT and take_profit <= 0)):
            _leg = "stop" if direction == Direction.LONG else "target"
            audit(trade_log,
                  f"Computed {_leg} at or below zero for {signal.symbol} — no idea",
                  action="analyze", result="SKIP",
                  data={"symbol": signal.symbol, "direction": direction.value,
                        "entry": entry, "sl": stop_loss, "tp": take_profit, "atr": atr})
            self._record_no_trade(signal.symbol, "level_below_zero",
                                  f"computed {_leg} {stop_loss if _leg == 'stop' else take_profit:.6g} "
                                  "at or below zero (volatility wider than the price)",
                                  entry=entry, sl=stop_loss, tp=take_profit)
            return None

        # The stop stays the market's. Leverage is derived from it at the
        # risk gate; `market_stop_levels` tightens only when that flag is off.
        stop_loss, take_profit, _lev_cap_line = market_stop_levels(
            direction, entry, stop_loss, take_profit)
        if _lev_cap_line:
            audit(trade_log, _lev_cap_line, action="leverage_sl_cap", result="TIGHTENED")

        # ── RSI hard block: reject trades into overbought/oversold ──
        rsi_val = indicators.get("rsi", 50)
        if direction == Direction.LONG and rsi_val >= CONFIG.analyzer.rsi_overbought_block:
            audit(trade_log,
                  f"LONG rejected: RSI {rsi_val:.1f} >= {CONFIG.analyzer.rsi_overbought_block} (overbought)",
                  action="rsi_block", result="BLOCKED")
            self._record_no_trade(signal.symbol, "rsi_block",
                                  f"LONG into overbought RSI {rsi_val:.1f}")
            return None
        if direction == Direction.SHORT and rsi_val <= CONFIG.analyzer.rsi_oversold_block:
            audit(trade_log,
                  f"SHORT rejected: RSI {rsi_val:.1f} <= {CONFIG.analyzer.rsi_oversold_block} (oversold)",
                  action="rsi_block", result="BLOCKED")
            self._record_no_trade(signal.symbol, "rsi_block",
                                  f"SHORT into oversold RSI {rsi_val:.1f}")
            return None

        # Tag source
        source = thesis.get("source", "unknown")

        # ── Strategy mode + MTF + smart money context for reasoning ──
        mode_tag = strategy_mode.value
        mtf_tag = ""
        if mtf_result and mtf_result.narrative:
            mtf_tag = f" MTF:{mtf_result.htf_trend}"
        sm_tag = ""
        if smart_money_score and abs(smart_money_score.composite_score) > 0.1:
            sm_tag = f" SM:{smart_money_score.composite_score:+.2f}"

        # Adaptive rounding: more decimal places for low-priced assets
        price_decimals = 6
        if entry < 1.0:
            price_decimals = 8
        elif entry < 100.0:
            price_decimals = 6

        # ── Classify signal type for hold-time profiling ──
        signal_type = self._classify_signal_type(
            indicators, signal, regime, thesis.get("source", "")
        )

        # ── Evidence-gated signal-family skip (SKIP_SIGNAL_TYPES) ──
        # The frozen-benchmark attribution under the LIVE partial-TP exit can flag
        # a family as a persistent drag; skip it rather than trade known-negative
        # edge. Default empty = trade all families.
        if _is_gated_signal_type(signal_type, CONFIG.analyzer.skip_signal_types):
            self._record_no_trade(signal.symbol, "signal_type",
                                  f"{signal_type} gated (SKIP_SIGNAL_TYPES)")
            return None

        # ── Minimum stop-distance floor (safety, MIN_STOP_DISTANCE_PCT) ──
        # A pathologically-tight ATR stop (low-vol / low-priced asset) gets
        # rejected by the venue as a conditional order (position left UNPROTECTED,
        # the live TAG case) or is tripped instantly by noise. Widen |entry - SL|
        # to a sane, placeable floor here — after every tighten-only adjustment
        # (leverage cap, structure snap) and before sizing, so position sizing
        # measures risk on the real (floored) stop. Never tightens; leaves TP,
        # so a stop that has to be widened to be placeable naturally lowers R:R
        # and the risk engine can reject it — a trade needing an un-placeable
        # stop for good R:R is a bad trade.
        stop_loss = _floor_stop_distance(
            entry, stop_loss, direction, CONFIG.analyzer.min_stop_distance_pct)

        # Guard: on very-low-priced assets the ATR-derived stop/target distance
        # can fall below tick precision, so rounding collapses SL/TP onto the
        # entry. That produces a TradeIdea the directional-sanity validator
        # rejects (raising and aborting the whole analysis/backtest run). Skip
        # the degenerate idea instead — no trade is the safe outcome.
        # The levels are recorded in significant digits, and a stop the floor
        # above widened stays at the floor as the risk gate reads it.
        _r_entry, _r_sl, _r_tp = record_idea_levels(
            entry, stop_loss, take_profit, is_long=direction == Direction.LONG,
            floor=CONFIG.analyzer.min_stop_distance_pct,
            min_places=price_decimals)
        _valid_long = direction == Direction.LONG and _r_sl < _r_entry < _r_tp
        _valid_short = direction == Direction.SHORT and _r_tp < _r_entry < _r_sl
        if _r_entry <= 0 or not (_valid_long or _valid_short):
            audit(trade_log,
                  f"Idea skipped: degenerate levels after rounding "
                  f"(entry={_r_entry}, sl={_r_sl}, tp={_r_tp}, {direction.value})",
                  action="analyze", result="SKIP",
                  data={"symbol": signal.symbol})
            self._record_no_trade(signal.symbol, "levels",
                                  "degenerate SL/TP after rounding",
                                  entry=_r_entry, sl=_r_sl, tp=_r_tp)
            return None

        # Candle-pattern entry veto (opt-in, default OFF). When a PULLBACK LIMIT
        # is about to be placed and the last closed bar prints a strong reversal
        # OPPOSING the trade, skip — the "pullback" may be a breakdown through
        # the fill zone. Only for limit entries; market orders are unaffected.
        if (getattr(CONFIG.analyzer, "candle_entry_veto_enabled", False) is True
                and order_type == "limit"):
            _veto = candle_entry_veto(candle_patterns, direction)
            # Higher-degree extension: a veto-grade opposing reversal on the
            # 4h/1d last CLOSED bar (from the all-timeframes candle map) also
            # vetoes — the degree ABOVE the trade printing "reversal" is
            # stronger evidence than the primary bar alone. Only active when
            # the map exists (candle_mtf_enabled) and the veto feature is on.
            if not _veto:
                _htf = (indicators.get("candle_mtf") or {}).get("htf_veto") or {}
                _veto = _htf.get(direction.value)
            if _veto:
                audit(trade_log, f"Idea vetoed by candle pattern: {_veto}",
                      action="analyze", result="SKIP", data={"symbol": signal.symbol})
                self._record_no_trade(signal.symbol, "candle_veto", _veto)
                return None

        # Liquidation-cascade chase veto (opt-in, default OFF pending A/B).
        # A recent bar whose range AND volume both exploded is forced-flow
        # territory: entering IN the flush direction fills at the extreme of
        # a move that mean-reverts once the liquidations are spent. Fading
        # the cascade is never vetoed. Applies to both order types — chasing
        # is bad at market and worse as a limit that fills on continuation.
        if getattr(CONFIG.analyzer, "cascade_veto_enabled", False) is True:
            try:
                from bot.risk.funding_clock import cascade_state, cascade_veto
                _cs = cascade_state(
                    highs, lows, closes, volumes, atr=atr_val,
                    range_atr_mult=CONFIG.analyzer.cascade_range_atr_mult,
                    vol_mult=CONFIG.analyzer.cascade_vol_mult,
                    recent_bars=CONFIG.analyzer.cascade_recent_bars)
                _cv = cascade_veto(direction.value, _cs)
                if _cv:
                    audit(trade_log, f"Idea vetoed by cascade: {_cv}",
                          action="analyze", result="SKIP",
                          data={"symbol": signal.symbol})
                    self._record_no_trade(signal.symbol, "cascade_veto", _cv)
                    return None
            except Exception as _cs_exc:
                logger.debug("cascade veto skipped: %s", _cs_exc)

        self._no_trade_reasons.pop(signal.symbol, None)
        idea = TradeIdea(
            id=f"TI-{uuid.uuid4().hex[:8]}",
            asset=signal.symbol,
            direction=direction,
            entry_price=_r_entry,
            stop_loss=_r_sl,
            take_profit=_r_tp,
            confidence=blended_confidence,
            blended_confidence_raw=_blended_confidence_raw,
            reasoning=(
                f"[{source}|{regime.value}|{mode_tag}|{strategy_type}|C={confluence:.2f}"
                f"{mtf_tag}{sm_tag}] {thesis.get('reasoning', '')}"
                f"{_shadow_narration(thesis)}"
            ),
            signals_used=list(indicators.keys()),
            # Higher-timeframe trend (daily-weighted) for the risk MTF gate.
            # "" when no MTF data was fed this bar (gate then skips).
            htf_trend=(mtf_result.htf_trend if mtf_result is not None else ""),
            # The producer, named. Left out, the idea carried the field's
            # default "unknown", and the public setup board filed every
            # engine signal under it as if it were a recorded source.
            source=ANALYZER_SOURCE,
            timestamp=datetime.now(UTC),
            order_type=order_type,
            strategy_type=strategy_type,
            signal_type=signal_type,
            # Provenance + evidence (audit fix #18)
            timeframe=timeframe,
            llm_confidence=_llm_confidence_on_record(thesis),
            confluence_score=round(float(confluence), 4),
            model_provider=thesis.get("model") or thesis.get("source"),
            prompt_hash=thesis.get("prompt_hash") or None,
            analysis_version=_ANALYSIS_VERSION,
            data_bars=indicators.get("data_bars"),
            data_thin=indicators.get("data_thin"),
            market_at_signal=price_on_record(market_at_signal),
            # The candles' own time, measured above before analysis began.
            newest_bar_close_ms=_bar_close_ms if _bar_close_ms > 0 else None,
            bar_age_at_analysis_s=_bar_age_s,
        )

        # Phase B: attach the per-voter breakdown so the decision recorder can
        # persist it (joined to outcome for voter-weight learning later).
        try:
            idea._confluence_votes = _confluence_votes
        except Exception as _sp_exc:
            note_signal_path_error("analyzer.confluence_votes_attach", _sp_exc)

        # The VWAP this analysis read, for the reversion exit. On the idea's
        # own field, so the executor records it on the position it opens.
        if signal_type == "vwap_reversion":
            idea.entry_vwap = price_on_record(indicators.get("vwap"))

        # ── Explainability Report ──
        try:
            # Feed the named voter breakdown into factor attribution — without
            # it, report.factors / top_bullish / top_bearish are always empty
            # and the decision picture can't say WHICH voters drove the call.
            _ex_labels = [b[0] for b in _confluence_votes]
            _ex_votes = [float(b[1]) for b in _confluence_votes]
            _ex_weights = [float(b[2]) for b in _confluence_votes]
            explain_report = self._explainability.explain(
                trade_id=idea.id,
                symbol=signal.symbol,
                direction=direction.value,
                indicators=indicators,
                regime=regime.value,
                confluence=confluence,
                confidence=blended_confidence,
                votes=_ex_votes,
                weights=_ex_weights,
                labels=_ex_labels,
                strategy_mode=mode_tag,
                mtf_narrative=mtf_result.narrative if mtf_result else "",
                smart_money_narrative=smart_money_score.narrative if smart_money_score else "",
            )
            audit(trade_log, f"Explainability: {explain_report.summary}",
                  action="explain", result="OK",
                  data={"compliance": explain_report.compliance.overall,
                        "top_bullish": explain_report.top_bullish,
                        "top_bearish": explain_report.top_bearish})
            # Guardian Flight Recorder: carry the deterministic explanation onto
            # the idea (like _confluence_votes above) so the decision seal can
            # persist it as provenance. Best-effort — never blocks the idea.
            try:
                idea._explain_report = explain_report.model_dump(mode="json")
            except Exception as _sp_exc:
                note_signal_path_error("analyzer.explain_report_attach", _sp_exc)
        except Exception as _sp_exc:
            note_signal_path_error("analyzer.explain_labels", _sp_exc)

        audit(trade_log, f"Trade idea: {idea.direction.value} {idea.asset}",
              action="analyze", result="IDEA",
              data=idea.model_dump(mode="json"))
        if self.why_not is not None:
            try:
                self.why_not.analysed(signal.symbol, "idea", ref=idea.id)
            except Exception as _sp_exc:
                note_signal_path_error("analyzer.why_not_idea_row", _sp_exc)
        return idea

    # -- Strategy Type Classification --

    @staticmethod
    def _classify_strategy_type(
        strategy_mode, regime, mode_tag: str,
        indicators: dict = None,
        mtf_result=None,
        order_flow=None,
        smart_money_score=None,
        signal=None,
    ) -> str:
        """Scoring-based strategy type classifier.

        Returns one of: "scalp", "intraday", "swing", "position"

        Uses 9 weighted factors (strategy mode, regime, ADX, RSI, Bollinger
        squeeze, ATR volatility, MTF alignment, smart money, volume spike)
        to score each type and pick the winner.

        The /scalp, /intraday, /swing, /momentum commands can override this
        by setting strategy_type directly on the TradeIdea.
        """
        from bot.core.strategy_modes import StrategyMode
        from bot.core.ta_utils import Regime

        scores = {"scalp": 0.0, "intraday": 0.0, "swing": 0.0, "position": 0.0}

        # ── Factor 1: Strategy mode (strongest signal, weight 3.0) ──
        mode_map = {
            StrategyMode.MEAN_REVERSION: {"scalp": 3.0},
            StrategyMode.LIQUIDITY_SWEEP: {"scalp": 2.5, "intraday": 0.5},
            StrategyMode.BREAKOUT: {"intraday": 1.5, "swing": 1.5},
            StrategyMode.TREND_CONTINUATION: {"swing": 3.0},
            StrategyMode.TURTLE_BREAKOUT: {"swing": 2.0, "position": 1.0},
            StrategyMode.CONSERVATIVE: {"intraday": 2.0, "swing": 1.0},
        }
        for k, v in mode_map.get(strategy_mode, {"intraday": 1.0}).items():
            scores[k] += v

        # ── Factor 2: Regime (weight 2.0) ──
        if regime in (Regime.RANGE, Regime.CHOP):
            scores["scalp"] += 1.0
            scores["intraday"] += 1.0
        elif regime == Regime.EXPANSION:
            scores["intraday"] += 1.0
            scores["swing"] += 1.0
        elif regime in (Regime.TREND_UP, Regime.TREND_DOWN):
            scores["swing"] += 1.5
            scores["position"] += 0.5

        # ── Factor 3: ADX trend strength (weight 1.5) ──
        if indicators:
            adx = indicators.get("adx", 0)
            if adx < 20:
                scores["scalp"] += 1.5  # no trend -> scalp
            elif adx < 30:
                scores["intraday"] += 1.0
                scores["swing"] += 0.5
            elif adx < 40:
                scores["swing"] += 1.5
            else:
                scores["swing"] += 1.0
                scores["position"] += 1.5  # strong trend -> position

            # ── Factor 4: RSI extremes (weight 1.0) ──
            rsi = indicators.get("rsi", 50)
            if rsi > 75 or rsi < 25:
                scores["scalp"] += 1.0  # extreme RSI -> quick fade
            elif rsi > 65 or rsi < 35:
                scores["intraday"] += 0.5

            # ── Factor 5: Bollinger squeeze (weight 0.8) ──
            kc_squeeze = indicators.get("kc_squeeze", False)
            if kc_squeeze:
                scores["intraday"] += 0.8  # squeeze = imminent breakout

            # ── Factor 6: ATR-based volatility (weight 1.0) ──
            atr = indicators.get("atr", 0)
            # AN-3: indicators never carries "close" (not stored by
            # _compute_indicators), so the old lookup was always 0 and fell
            # through to signal.price. Use signal.price directly.
            price = signal.price if signal else 0
            if price > 0 and atr > 0:
                atr_pct = (atr / price) * 100
                if atr_pct > 5:  # high vol
                    scores["scalp"] += 1.0  # high vol = quick in/out
                elif atr_pct < 1.5:  # low vol
                    scores["swing"] += 0.5
                    scores["position"] += 0.5

        # ── Factor 7: Multi-timeframe alignment (weight 1.5) ──
        if mtf_result is not None:
            alignment = getattr(mtf_result, "alignment_score", 0)
            aligned_count = len(getattr(mtf_result, "aligned_timeframes", []))
            if abs(alignment) > 0.6 and aligned_count >= 2:
                scores["swing"] += 1.0
                scores["position"] += 1.0  # strong MTF = longer hold
            elif abs(alignment) < 0.3:
                scores["scalp"] += 0.5  # weak MTF = quick trade
            # Break of structure or change of character -> swing
            if getattr(mtf_result, "bos_detected", False):
                scores["swing"] += 0.5
            if getattr(mtf_result, "choch_detected", False):
                scores["intraday"] += 0.5

        # ── Factor 8: Smart money / whale activity (weight 1.5) ──
        if smart_money_score is not None:
            composite = abs(getattr(smart_money_score, "composite_score", 0))
            if composite > 0.6:
                scores["position"] += 1.5  # strong smart money -> ride it
                scores["swing"] += 0.5
            elif composite > 0.3:
                scores["swing"] += 1.0

        # ── Factor 9: Volume spike (weight 0.5) ──
        if signal is not None and getattr(signal, "volume_spike", False):
            scores["scalp"] += 0.5  # volume = liquidity for quick exit

        # ── Pick winner ──
        best_type = max(scores, key=scores.get)
        return best_type

    @staticmethod
    def _classify_signal_type(indicators: dict, signal: MarketSignal, regime, thesis_source: str) -> str:
        """Classify the primary signal type that drove this trade idea.

        Maps to optimal hold-time profiles:
        - momentum_confluence: core LLM + 10-voter signal (2-8h)
        - vwap_reversion: mean-reversion near VWAP (30min-2h)
        - regime_trend: strong trend regime play (1-3 days)
        - volume_spike: OBV/taker volume breakout (15-90min)
        - funding_arb: funding rate driven (avoid unless swing)
        """
        from bot.core.ta_utils import Regime

        # Volume spike is highest priority — it time-decays fastest
        if signal.volume_spike:
            vol_osc = indicators.get("vol_oscillator", 0)
            if vol_osc > 20 or indicators.get("capitulation_sell") or indicators.get("capitulation_buy"):
                return "volume_spike"

        # VWAP reversion: price near VWAP in RANGE/CHOP regime. When the band
        # feature is on, "near" is volatility-adaptive (within ±0.5σ of VWAP)
        # instead of a fixed 0.5% — which is too wide for BTC and too tight for
        # a volatile alt.
        vwap = indicators.get("vwap")
        if vwap and vwap > 0 and regime in (Regime.RANGE, Regime.CHOP):
            u1 = indicators.get("vwap_upper_1")
            if CONFIG.analyzer.vwap_bands_vote_enabled and u1 and u1 > vwap:
                near = abs(signal.price - vwap) <= 0.5 * (u1 - vwap)
            else:
                near = abs(signal.price - vwap) / vwap * 100 < 0.5
            if near:
                return "vwap_reversion"

        # Regime trend: strong trend with ADX > 30
        adx = indicators.get("adx", 0)
        if regime in (Regime.TREND_UP, Regime.TREND_DOWN) and adx > 30:
            return "regime_trend"

        # Default: momentum confluence (the core LLM signal)
        return "momentum_confluence"

    # -- Technical Indicators --

    @staticmethod
    @staticmethod
    def _session_anchor_index(times: Optional[np.ndarray]) -> int:
        """Index of the first bar in the SAME UTC day as the latest bar (the
        session open). Returns 0 when timestamps are unavailable/degenerate, so
        the caller falls back to the full window."""
        if times is None or len(times) == 0:
            return 0
        try:
            day = int(times[-1] // 86_400_000)  # UTC day number from epoch ms
            idx = len(times) - 1
            while idx > 0 and int(times[idx - 1] // 86_400_000) == day:
                idx -= 1
            return idx
        except (ValueError, TypeError, OverflowError):
            return 0

    @staticmethod
    def _session_vwap(typical_price: np.ndarray, volumes: np.ndarray,
                      times: Optional[np.ndarray]) -> Optional[float]:
        """Session-anchored VWAP over bars from the current UTC day's open to now.
        Returns None when it can't be computed (no timestamps, zero volume in the
        session) so the caller keeps the full-window VWAP."""
        idx = Analyzer._session_anchor_index(times)
        seg_tp = typical_price[idx:]
        seg_vol = volumes[idx:]
        sv = float(np.sum(seg_vol))
        if sv <= 0:
            return None
        return float(np.sum(seg_tp * seg_vol) / sv)

    @staticmethod
    def _compute_indicators(
        highs: np.ndarray, lows: np.ndarray, closes: np.ndarray,
        volumes: Optional[np.ndarray] = None,
        opens: Optional[np.ndarray] = None,
        times: Optional[np.ndarray] = None,
    ) -> Optional[dict]:
        """
        Calculate RSI-14, MACD (12/26/9), Bollinger Bands (20/2),
        True ATR-14, ADX-14, and VWAP approximation.

        Returns None if insufficient data (< 30 bars) — fail-closed design.
        """
        if len(closes) < 30:
            return None

        results: dict = {}

        # ── RSI-14 (Wilder's smoothing) ──
        deltas = np.diff(closes)
        gain = np.where(deltas > 0, deltas, 0.0)
        loss = np.where(deltas < 0, -deltas, 0.0)

        # Use Wilder's exponential smoothing, not simple average
        period = 14
        if len(gain) >= period:
            avg_gain = np.mean(gain[:period])
            avg_loss = np.mean(loss[:period])
            for i in range(period, len(gain)):
                avg_gain = (avg_gain * (period - 1) + gain[i]) / period
                avg_loss = (avg_loss * (period - 1) + loss[i]) / period
            if avg_gain <= 1e-12 and avg_loss <= 1e-12:
                # Perfectly flat market: no gains AND no losses. rs would be
                # 0/epsilon → RSI=0 (max oversold, a spurious bullish vote);
                # the neutral reading is 50 (audit fix #11).
                results["rsi"] = 50.0
            else:
                rs = avg_gain / max(avg_loss, 1e-10)
                results["rsi"] = round(100 - 100 / (1 + rs), 2)
        else:
            avg_gain = np.mean(gain) if len(gain) > 0 else 0
            avg_loss = np.mean(loss) if len(loss) > 0 else 1e-10
            if avg_gain <= 1e-12 and avg_loss <= 1e-12:
                results["rsi"] = 50.0
            else:
                rs = avg_gain / max(avg_loss, 1e-10)
                results["rsi"] = round(100 - 100 / (1 + rs), 2)

        # ── MACD (12, 26, 9) — full-history EMA ──
        ema12 = _ema(closes, 12)
        ema26 = _ema(closes, 26)
        macd_line = ema12 - ema26
        signal_line = _ema(macd_line, 9)  # EMA of full MACD line, not truncated
        macd_histogram = macd_line - signal_line
        results["macd"] = record_level(float(macd_line[-1]))
        results["macd_signal"] = record_level(float(signal_line[-1]))
        results["macd_histogram"] = record_level(float(macd_histogram[-1]))

        # ── Bollinger Bands (20, 2) ──
        if len(closes) >= 20:
            sma20 = np.mean(closes[-20:])
            std20 = np.std(closes[-20:], ddof=0)
            results["bb_upper"] = record_level(sma20 + 2 * std20)
            results["bb_lower"] = record_level(sma20 - 2 * std20)
            results["bb_mid"] = record_level(sma20)
            bb_width = (results["bb_upper"] - results["bb_lower"]) / sma20 if sma20 > 0 else 0
            results["bb_width"] = round(bb_width, 6)
            # %B: where price sits in the band (0=lower, 1=upper)
            bb_range = results["bb_upper"] - results["bb_lower"]
            results["bb_pct_b"] = round(
                (closes[-1] - results["bb_lower"]) / bb_range if bb_range > 0 else 0.5, 4
            )

        # ── True ATR-14 (proper true range) ──
        if len(highs) >= 2:
            tr_hl = highs[1:] - lows[1:]
            tr_hc = np.abs(highs[1:] - closes[:-1])
            tr_lc = np.abs(lows[1:] - closes[:-1])
            true_range = np.maximum(tr_hl, np.maximum(tr_hc, tr_lc))
            if len(true_range) >= 14:
                # Wilder's ATR
                period = 14
                atr_vals = np.zeros(len(true_range))
                atr_vals[period-1] = np.mean(true_range[:period])
                for i in range(period, len(true_range)):
                    atr_vals[i] = (atr_vals[i-1] * (period - 1) + true_range[i]) / period
                atr = float(atr_vals[-1])
            else:
                atr = np.mean(true_range)
            # Six significant digits, not six DECIMAL PLACES: the old
            # grid recorded 0.0 for every asset priced below a cent,
            # off a perfectly healthy range (bot/core/signal_levels.py).
            results["atr"] = record_atr(atr)
        else:
            results["atr"] = record_atr(closes[-1] * 0.02)

        # ── ADX-14 (Average Directional Index) ──
        adx_data = _compute_adx(highs, lows, closes, 14)
        results["adx"] = adx_data["adx"]
        results["plus_di"] = adx_data["plus_di"]
        results["minus_di"] = adx_data["minus_di"]

        # ── VWAP (if volume available) ──
        # NOTE: this "vwap" is a FULL-WINDOW cumulative VWAP — anchored to bar[0]
        # of the fetched window (~100 bars), so it drifts as the window slides and
        # is NOT the session VWAP traders mean. The session-anchored value (from
        # the current UTC day's first bar) is exposed below as "vwap_session";
        # when CONFIG.analyzer.vwap_session_anchored is ON it replaces "vwap".
        if volumes is not None and len(volumes) > 0:
            typical_price = (highs + lows + closes) / 3
            cum_tp_vol = np.cumsum(typical_price * volumes)
            cum_vol = np.cumsum(volumes)
            vwap = cum_tp_vol[-1] / cum_vol[-1] if cum_vol[-1] > 0 else closes[-1]
            results["vwap"] = record_level(float(vwap))
            # Preserve the full-window value even if session-anchoring overwrites
            # "vwap" below — setup-matched anchoring (position setups) reads it.
            results["vwap_full"] = record_level(float(vwap))

            # Session-anchored VWAP (anchored to the current UTC day's first bar).
            session_vwap = Analyzer._session_vwap(typical_price, volumes, times)
            if session_vwap is not None:
                results["vwap_session"] = record_level(float(session_vwap))
                if getattr(CONFIG.analyzer, "vwap_session_anchored", False):
                    results["vwap"] = results["vwap_session"]

            # Rolling VWAP variants (20-bar and 50-bar lookbacks)
            for anchor_len, label in [(20, "vwap_20"), (50, "vwap_50")]:
                if len(volumes) >= anchor_len:
                    seg_tp = typical_price[-anchor_len:]
                    seg_vol = volumes[-anchor_len:]
                    cv = np.sum(seg_tp * seg_vol)
                    sv = np.sum(seg_vol)
                    results[label] = record_level(float(cv / sv) if sv > 0 else float(closes[-1]))

            # VWAP slope (gated): % change of the cumulative VWAP over the last
            # ~10 bars, so a directional bias can be dampened when it fights a
            # rising/falling anchor (see slope_adjusted_vote).
            if getattr(CONFIG.analyzer, "vwap_slope_vote_enabled", False):
                try:
                    from bot.core.vwap import vwap_slope_pct
                    vwap_series = cum_tp_vol / np.maximum(cum_vol, 1e-10)
                    sp = vwap_slope_pct(vwap_series, lookback=10)
                    if sp is not None:
                        results["vwap_slope_pct"] = round(sp, 6)
                except Exception as _sp_exc:
                    note_signal_path_error("analyzer.vwap_slope", _sp_exc)

            # Anchored VWAP (gated): reset at the most recent structural ZigZag
            # pivot — the institutional "average price since the swing" level.
            if getattr(CONFIG.analyzer, "vwap_anchored_pivot_enabled", False):
                try:
                    from bot.core.vwap import anchored_vwap_from_last_pivot
                    av = anchored_vwap_from_last_pivot(highs, lows, closes, volumes)
                    if av is not None and av > 0:
                        results["vwap_anchored"] = record_level(float(av))
                except Exception as _sp_exc:
                    note_signal_path_error("analyzer.anchored_vwap", _sp_exc)

        # ── OBV (On-Balance Volume) ──
        if volumes is not None and len(volumes) > 1:
            obv = _compute_obv(closes, volumes)
            results["obv"] = round(float(obv[-1]), 2)
            # OBV trend: compare last 5 vs previous 5
            if len(obv) >= 10:
                obv_recent = float(np.mean(obv[-5:]))
                obv_prev = float(np.mean(obv[-10:-5]))
                # THREE-VALUED. `rising if > else falling` read EQUAL as
                # falling, and a series whose volume the venue did not state
                # (sanitized to 0 by `analyze()`) has an OBV of 0 throughout:
                # driven, the OBV voter cast -1.0 at weight 0.6 off a volume
                # nobody read. Equal is flat, and flat is not a vote. A
                # non-finite OBV is no reading at all.
                if not (math.isfinite(obv_recent) and math.isfinite(obv_prev)):
                    pass
                elif obv_recent > obv_prev:
                    results["obv_trend"] = "rising"
                elif obv_recent < obv_prev:
                    results["obv_trend"] = "falling"
                else:
                    results["obv_trend"] = "flat"
            else:
                results["obv_trend"] = "neutral"

        # ── Fibonacci Retracement Levels ──
        fib = _compute_fibonacci(highs, lows, closes)
        results.update(fib)

        # ── Volume Profile (POC + Value Area) ──
        if volumes is not None and len(volumes) >= 10:
            vp = compute_volume_profile(highs, lows, closes, volumes)
            if vp is not None:
                # Cache for analyze()'s VP block (audit: the full 50-bin
                # histogram ran twice per symbol per scan).
                results["_vp_basic"] = vp
                results["poc_price"] = vp.poc
                results["value_area_high"] = vp.vah
                results["value_area_low"] = vp.val
                results["price_vs_poc"] = vp.price_vs_poc
                poc_dist = abs(closes[-1] - vp.poc) / closes[-1] * 100 if closes[-1] > 0 else 0
                results["poc_distance_pct"] = round(poc_dist, 2)

        # ── Volume Oscillator (5/20 EMA ratio) ──
        if volumes is not None and len(volumes) >= 20:
            vol_ema5 = float(_ema(volumes, 5)[-1])
            vol_ema20 = float(_ema(volumes, 20)[-1])
            results["vol_oscillator"] = round(
                (vol_ema5 - vol_ema20) / vol_ema20 * 100 if vol_ema20 > 0 else 0, 2
            )
            results["vol_momentum"] = "expanding" if results["vol_oscillator"] > 10 else (
                "contracting" if results["vol_oscillator"] < -10 else "neutral"
            )

        # ── Taker Volume proxy (up-volume vs down-volume) ──
        if volumes is not None and len(volumes) > 1:
            price_changes = np.diff(closes)
            up_vol = np.sum(volumes[1:][price_changes > 0])
            down_vol = np.sum(volumes[1:][price_changes < 0])
            total_vol = up_vol + down_vol
            results["taker_buy_ratio"] = round(float(up_vol / total_vol) if total_vol > 0 else 0.5, 4)
            results["taker_sell_ratio"] = round(float(down_vol / total_vol) if total_vol > 0 else 0.5, 4)
            results["taker_imbalance"] = round(float((up_vol - down_vol) / total_vol) if total_vol > 0 else 0, 4)

        # ── Money Flow Index (14) — volume-weighted RSI (advertised but never
        # implemented until the signal-stack audit). Typical-price money flow
        # split by direction, Wilder-style ratio. ──
        if volumes is not None and len(closes) >= 15:
            tp = (highs + lows + closes) / 3.0
            mf = tp * volumes
            d_tp = np.diff(tp[-15:])
            mf_win = mf[-14:]
            pos = float(np.sum(mf_win[d_tp > 0]))
            neg = float(np.sum(mf_win[d_tp < 0]))
            if pos + neg > 0:
                results["mfi"] = round(100.0 * pos / (pos + neg), 2)

        # ── Per-bar volume spike: last CLOSED bar vs SMA-20 of prior volumes.
        # The scanner-level signal.volume_spike compares the rolling 24h sum
        # between scans — a quantity that essentially never doubles in 5
        # minutes, leaving the voter inert. This is the bar-level read. ──
        if volumes is not None and len(volumes) >= 21:
            _v_prior = volumes[-21:-1]
            _v_avg = float(np.mean(_v_prior))
            if _v_avg > 0:
                results["vol_spike_bar_ratio"] = round(float(volumes[-1]) / _v_avg, 3)
                results["vol_spike_bar"] = bool(volumes[-1] >= 2.0 * _v_avg)
                results["vol_spike_bar_dir"] = 1 if closes[-1] >= closes[-2] else -1

        # ── Keltner Channels (EMA-20 ± 2×ATR) ──
        if len(closes) >= 20 and "atr" in results:
            kc_mid = float(_ema(closes, 20)[-1])
            kc_atr = results["atr"]
            results["kc_upper"] = record_level(kc_mid + 2 * kc_atr)
            results["kc_lower"] = record_level(kc_mid - 2 * kc_atr)
            results["kc_mid"] = record_level(kc_mid)
            # Squeeze: Bollinger inside Keltner = low volatility compression
            if "bb_upper" in results and "bb_lower" in results:
                results["kc_squeeze"] = (results["bb_upper"] < results["kc_upper"] and
                                          results["bb_lower"] > results["kc_lower"])
                # Previous-bar squeeze state, so the regime can detect the
                # RELEASE transition (on -> off) instead of compression itself.
                # Prior-bar Keltner width reuses the current ATR (it moves
                # little bar-to-bar and avoids a second full ATR pass).
                if len(closes) >= 21:
                    _pc = closes[:-1]
                    _bb_mid_p = float(np.mean(_pc[-20:]))
                    _bb_sd_p = float(np.std(_pc[-20:]))
                    _kc_mid_p = float(_ema(_pc, 20)[-1])
                    results["kc_squeeze_prev"] = (
                        _bb_mid_p + 2 * _bb_sd_p < _kc_mid_p + 2 * kc_atr
                        and _bb_mid_p - 2 * _bb_sd_p > _kc_mid_p - 2 * kc_atr)

        # ── EMA Ribbon (9/21) — trend filter ──
        if len(closes) >= 21:
            ema9 = float(_ema(closes, 9)[-1])
            ema21 = float(_ema(closes, 21)[-1])
            results["ema_9"] = record_level(ema9)
            results["ema_21"] = record_level(ema21)
            results["ema_ribbon_spread"] = round((ema9 - ema21) / ema21 * 100, 4) if ema21 > 0 else 0
            results["ema_ribbon_trend"] = "bullish" if ema9 > ema21 else "bearish"

        # ── Stochastic Oscillator (14, 3, 3) — momentum + overbought/oversold ──
        stoch_k_period = 14
        stoch_smooth = 3
        if len(closes) >= stoch_k_period + stoch_smooth:
            # Raw %K: (Close - Lowest Low) / (Highest High - Lowest Low) * 100.
            # #40: vectorized rolling max/min over the period window instead of a
            # per-bar Python loop over the whole array — numerically identical
            # (same windowed max/min and the hh<=ll → 50.0 fallback).
            from numpy.lib.stride_tricks import sliding_window_view
            hh = sliding_window_view(highs, stoch_k_period).max(axis=1)
            ll = sliding_window_view(lows, stoch_k_period).min(axis=1)
            last_close = closes[stoch_k_period - 1:]
            denom = hh - ll
            raw_k = np.full(len(denom), 50.0)
            _ok = denom > 0
            raw_k[_ok] = (last_close[_ok] - ll[_ok]) / denom[_ok] * 100
            # Smooth %K (3-period SMA of raw %K)
            if len(raw_k) >= stoch_smooth:
                smooth_k = np.convolve(raw_k, np.ones(stoch_smooth) / stoch_smooth, mode='valid')
                # %D = 3-period SMA of smooth %K
                if len(smooth_k) >= stoch_smooth:
                    smooth_d = np.convolve(smooth_k, np.ones(stoch_smooth) / stoch_smooth, mode='valid')
                    results["stoch_k"] = round(float(smooth_k[-1]), 2)
                    results["stoch_d"] = round(float(smooth_d[-1]), 2)
                    # Crossover detection
                    if len(smooth_k) >= 2 and len(smooth_d) >= 2:
                        results["stoch_cross_up"] = (smooth_k[-1] > smooth_d[-1] and
                                                      smooth_k[-2] <= smooth_d[-2])
                        results["stoch_cross_down"] = (smooth_k[-1] < smooth_d[-1] and
                                                        smooth_k[-2] >= smooth_d[-2])
                    # Divergence: price makes new low but stoch makes higher low (bullish)
                    if len(smooth_k) >= 20:
                        price_low_10 = float(np.min(closes[-10:]))
                        price_low_prev = float(np.min(closes[-20:-10]))
                        stoch_low_10 = float(np.min(smooth_k[-10:]))
                        stoch_low_prev = float(np.min(smooth_k[-20:-10]))
                        results["stoch_bull_div"] = (price_low_10 < price_low_prev and
                                                      stoch_low_10 > stoch_low_prev)
                        price_high_10 = float(np.max(closes[-10:]))
                        price_high_prev = float(np.max(closes[-20:-10]))
                        stoch_high_10 = float(np.max(smooth_k[-10:]))
                        stoch_high_prev = float(np.max(smooth_k[-20:-10]))
                        results["stoch_bear_div"] = (price_high_10 > price_high_prev and
                                                      stoch_high_10 < stoch_high_prev)

        # ── Donchian Channels (20-period) — Turtle Breakout ──
        # Audit fix: the channel EXCLUDES the current bar. Including it made
        # the breakout self-defeating — closes[-1] >= max(highs incl. own
        # high) requires closing exactly at the 20-bar max's own high, so the
        # donchian voter and TURTLE_BREAKOUT trigger almost never fired.
        # Standard Turtle compares price to the PRIOR N-bar channel.
        dc_period = 20
        if len(closes) >= dc_period + 1:
            dc_high = float(np.max(highs[-(dc_period + 1):-1]))
            dc_low = float(np.min(lows[-(dc_period + 1):-1]))
            dc_mid = (dc_high + dc_low) / 2
            results["dc_upper"] = record_level(dc_high)
            results["dc_lower"] = record_level(dc_low)
            results["dc_mid"] = record_level(dc_mid)
            results["dc_width"] = round((dc_high - dc_low) / dc_low * 100 if dc_low > 0 else 0, 4)
            # Breakout detection: close beyond the prior channel
            results["dc_breakout_high"] = float(closes[-1]) >= dc_high
            results["dc_breakout_low"] = float(closes[-1]) <= dc_low
            # Position within channel (0=bottom, 1=top)
            results["dc_position"] = round(
                (closes[-1] - dc_low) / (dc_high - dc_low) if dc_high > dc_low else 0.5, 4
            )
            # 55-period Donchian for Turtle system confirmation (same
            # prior-channel convention)
            dc55_period = min(55, len(closes) - 1)
            if dc55_period >= 40:
                dc55_high = float(np.max(highs[-(dc55_period + 1):-1]))
                dc55_low = float(np.min(lows[-(dc55_period + 1):-1]))
                results["dc55_upper"] = record_level(dc55_high)
                results["dc55_lower"] = record_level(dc55_low)
                results["dc55_breakout_high"] = float(closes[-1]) >= dc55_high
                results["dc55_breakout_low"] = float(closes[-1]) <= dc55_low

        # ── Reversal Signal Detection ──
        if opens is not None and len(opens) >= 3 and len(closes) >= 3:
            # Pin bar: long wick, small body, wick >= 2x body
            body = abs(closes[-1] - opens[-1])
            upper_wick = highs[-1] - max(closes[-1], opens[-1])
            lower_wick = min(closes[-1], opens[-1]) - lows[-1]
            candle_range = highs[-1] - lows[-1]
            if candle_range > 0:
                body_ratio = body / candle_range
                results["pin_bar_bullish"] = (lower_wick >= 2 * body and
                                               body_ratio < 0.35 and
                                               upper_wick < body)
                results["pin_bar_bearish"] = (upper_wick >= 2 * body and
                                               body_ratio < 0.35 and
                                               lower_wick < body)
            # Inside bar: current bar fully contained within previous bar
            results["inside_bar"] = (highs[-1] <= highs[-2] and lows[-1] >= lows[-2])
            # Capitulation volume: extreme volume + large red candle
            if volumes is not None and len(volumes) >= 20:
                avg_vol_20 = float(np.mean(volumes[-20:]))
                cur_vol = float(volumes[-1])
                # C2-19 FIX: Explicit guard-first to prevent division by zero.
                # Previously the ternary bound to only the right operand.
                is_large_red = (
                    candle_range > 0
                    and closes[-1] < opens[-1]
                    and body / candle_range > 0.6
                )
                is_large_green = (
                    candle_range > 0
                    and closes[-1] > opens[-1]
                    and body / candle_range > 0.6
                )
                results["capitulation_sell"] = (cur_vol >= 3 * avg_vol_20 and is_large_red)
                results["capitulation_buy"] = (cur_vol >= 3 * avg_vol_20 and is_large_green)
                results["vol_capitulation_ratio"] = round(cur_vol / avg_vol_20 if avg_vol_20 > 0 else 1.0, 2)

        # ── VWAP Bands (±1σ, ±2σ) — intraday statistical extremes ──
        # Audit fix #22: deviation is measured around the SAME anchor the bands
        # are centered on (results["vwap"], which is session-anchored under the
        # default). Previously the dispersion was computed against the
        # cumulative full-window VWAP series while the center was the session
        # value — a center/reference mismatch that skewed band widths.
        if volumes is not None and len(volumes) >= 20 and "vwap" in results:
            typical_price = (highs + lows + closes) / 3
            _band_center = float(results["vwap"])
            vwap_dev = np.sqrt(np.mean((typical_price[-20:] - _band_center) ** 2))
            results["vwap_upper_1"] = record_level(_band_center + vwap_dev)
            results["vwap_lower_1"] = record_level(_band_center - vwap_dev)
            results["vwap_upper_2"] = record_level(_band_center + 2 * vwap_dev)
            results["vwap_lower_2"] = record_level(_band_center - 2 * vwap_dev)

        # ── Session Range (last 24 bars as session proxy) ──
        session_len = min(24, len(closes))
        results["session_high"] = record_level(float(np.max(highs[-session_len:])))
        results["session_low"] = record_level(float(np.min(lows[-session_len:])))
        results["session_range_pct"] = round(
            (results["session_high"] - results["session_low"]) / results["session_low"] * 100
            if results["session_low"] > 0 else 0, 4
        )
        results["session_position"] = round(
            (closes[-1] - results["session_low"]) /
            (results["session_high"] - results["session_low"])
            if results["session_high"] > results["session_low"] else 0.5, 4
        )

        # ── Candlestick Patterns ──
        # Need opens from candles — caller must pass them. Accept via highs[0] proxy
        # or use the static method directly in analyze(). Store placeholder here.
        # Actual detection happens in analyze() where we have opens.

        # ── Post-computation NaN/Inf sanitizer ──
        # Guard against NaN or Inf leaking from any indicator computation
        # (e.g. division by zero edge cases, empty-window statistics).
        _RSI_DEFAULT = 50.0
        for key, val in results.items():
            if isinstance(val, float) and not math.isfinite(val):
                results[key] = _RSI_DEFAULT if key == "rsi" else 0.0
            elif isinstance(val, (np.floating,)) and not np.isfinite(val):
                results[key] = _RSI_DEFAULT if key == "rsi" else 0.0

        return results

    @staticmethod
    def _direction_guard_action(direction, confluence: float,
                                haircut_margin: float,
                                veto_margin: float) -> Optional[str]:
        """Pure decision for the LLM direction guard (audit fix #1).

        Returns "veto" when the thesis direction opposes the deterministic
        confluence consensus by >= veto_margin, "haircut" when it opposes by
        >= haircut_margin, else None. Confluence 0.5 is neutral; deviation
        above/below is the bullish/bearish consensus strength.
        """
        dev = confluence - 0.5
        opposes = ((direction == Direction.LONG and dev < 0)
                   or (direction == Direction.SHORT and dev > 0))
        if not opposes:
            return None
        if abs(dev) >= veto_margin:
            return "veto"
        if abs(dev) >= haircut_margin:
            return "haircut"
        return None

    # -- Regime Detection --

    def _calibration_applied(self) -> bool:
        """Is a fitted calibration curve being applied to this confidence?

        Two facts, and the flag is only one of them. With
        CONFIDENCE_CALIBRATION_ENABLED on and no curve fitted yet (fewer than
        its minimum of closes), `calibrate` is exact identity: nothing about the
        confidence has been checked against an outcome. A curve that cannot be
        read is not an applied one either.
        """
        if not CONFIG.analyzer.confidence_calibration_enabled:
            return False
        try:
            cal = self._get_calibrator()
            return bool(cal is not None and cal.is_ready())
        except Exception:
            return False

    def _blend_weights(self) -> tuple[float, float]:
        """Return the (llm_weight, confluence_weight) used to blend confidence.

        Normally the configured weights (0.6 / 0.4). When the uncalibrated-LLM
        guard is ON and no fitted calibration curve is being applied, the LLM's
        confidence is unproven against realized outcomes, so its weight is capped
        at ``uncalibrated_llm_weight_cap`` and the freed weight is shifted to the
        deterministic, auditable confluence score (the total is preserved). The
        cap lifts once a fitted curve is applied.

        IT LIFTED ON THE FLAG, which was on by default, so it never held: with no
        curve fitted the calibration is identity and the LLM ran at 0.6 on a
        confidence nothing had checked -- while the frozen benchmark, which
        forces calibration off, measured the capped 0.4 / 0.6 blend, and the
        0.60 confidence floor was tuned there. A config flag is not the state it
        configures.
        """
        cfg = CONFIG.analyzer
        llm_w = cfg.llm_weight
        conf_w = cfg.confluence_weight
        if (getattr(cfg, "uncalibrated_llm_weight_cap_enabled", False)
                and not self._calibration_applied()):
            cap = cfg.uncalibrated_llm_weight_cap
            if llm_w > cap:
                conf_w += (llm_w - cap)  # preserve the total weight
                llm_w = cap
        return llm_w, conf_w

    def _regime_hard_gate_reason(
        self, regime: Regime, direction: Direction, adx: float
    ) -> Optional[str]:
        """Return a no-trade reason if the regime HARD gate blocks this entry,
        else None. Pure decision logic (no side effects) so it is unit-testable.

        Gates (only consulted when CONFIG.analyzer.regime_hard_gates_enabled):
          - CHOP / UNKNOWN regime → block (no directional edge).
          - Counter-trend entry into a STRONG trend (ADX >= regime_strong_adx):
            SHORT in TREND_UP, or LONG in TREND_DOWN → block.
        """
        strong = CONFIG.analyzer.regime_strong_adx
        if regime == Regime.CHOP:
            return "CHOP regime — no directional edge"
        if regime == Regime.UNKNOWN:
            return "UNKNOWN regime — insufficient regime signal"
        if regime == Regime.TREND_UP and direction == Direction.SHORT and adx >= strong:
            return f"counter-trend SHORT in strong TREND_UP (ADX {adx:.0f} >= {strong:.0f})"
        if regime == Regime.TREND_DOWN and direction == Direction.LONG and adx >= strong:
            return f"counter-trend LONG in strong TREND_DOWN (ADX {adx:.0f} >= {strong:.0f})"
        return None

    def _detect_regime(self, indicators: dict, symbol: str) -> Regime:
        """
        Classify market regime using ADX + directional indicators + squeeze,
        with a 3-reading confirmation window to prevent whipsaw flips.

        Raw classification logic (unchanged):
        ADX > 25 + DI+ > DI- → TREND_UP
        ADX > 25 + DI- > DI+ → TREND_DOWN
        ADX 20-30 + squeeze releasing → EXPANSION (breakout from compression)
        ADX < 20             → RANGE (mean-reversion favorable)
        ADX 20-25            → CHOP (no clear structure)

        Smoothing: requires 2/3 of the last readings for a symbol to agree
        before switching regime. If no consensus, keep the previous regime.
        """
        adx = indicators.get("adx", 0)
        plus_di = indicators.get("plus_di", 0)
        minus_di = indicators.get("minus_di", 0)
        squeeze = indicators.get("kc_squeeze", False)
        squeeze_prev = indicators.get("kc_squeeze_prev", False)

        # -- Raw regime classification --
        # EXPANSION is the squeeze RELEASE (was on, now off) per its own
        # definition in ta_utils. The old test fired while the squeeze was
        # still ON — i.e. during compression, the opposite condition — and
        # granted the expansion confidence bonus in the middle of chop.
        if (not squeeze) and squeeze_prev and 18 <= adx <= 35:
            raw = Regime.EXPANSION
        elif adx > 25:
            raw = Regime.TREND_UP if plus_di > minus_di else Regime.TREND_DOWN
        elif adx < 20:
            raw = Regime.RANGE
        else:
            raw = Regime.CHOP

        # -- Persistence / smoothing --
        # EXPANSION bypasses smoothing (audit: EXPANSION starved). It is a
        # single-bar squeeze-RELEASE event by construction — requiring 2-of-3
        # consecutive readings meant the release bar could never reach
        # consensus, so the boost/1.3x sizing/narrowed thresholds were dead in
        # live. The release latches immediately for this read; the next
        # non-expansion bar resolves through normal smoothing again.
        if raw == Regime.EXPANSION:
            self._regime_history.append((symbol, raw.value))
            self._current_regimes[symbol] = raw
            return raw
        self._regime_history.append((symbol, raw.value))
        # Keep history bounded (max 3 entries per symbol is enough;
        # cap total list at 300 to avoid unbounded growth across symbols)
        if len(self._regime_history) > 300:
            self._regime_history = self._regime_history[-200:]

        # Gather last 3 readings for this symbol
        recent = [v for s, v in self._regime_history if s == symbol][-3:]

        # Check for consensus: 2 out of last 3 readings must agree
        from collections import Counter
        counts = Counter(recent)
        consensus_value, consensus_count = counts.most_common(1)[0]

        if consensus_count >= 2:
            smoothed = Regime(consensus_value)
        else:
            # No consensus — keep previous regime if we have one
            smoothed = self._current_regimes.get(symbol, raw)

        self._current_regimes[symbol] = smoothed
        return smoothed

    # -- Confluence Scoring --

    @staticmethod
    def _order_flow_opposition(order_flow, direction) -> tuple[float, float, float]:
        """Measure how strongly order flow opposes a chosen direction.

        Returns (opposition, of_confidence, of_bias):
          - of_bias: mean microstructure bias in [-1, 1] (+ = bullish)
          - opposition: in [0, 1]; >0 only when flow opposes ``direction``
          - of_confidence: the snapshot's own data confidence
        Aligned or absent flow returns opposition 0.0 — the guard never
        manufactures opposition where the evidence doesn't support it.
        """
        of_conf = float(getattr(order_flow, "confidence", 0.0) or 0.0)
        if order_flow is None or of_conf <= 0.0:
            return 0.0, 0.0, 0.0
        comps = getattr(order_flow, "components_ok", set()) or set()
        of_dir, n = 0.0, 0
        # An empty book is "book" in the components (the liquidity guard
        # refuses it on its zero depth) and has no imbalance: its 0.0 would
        # halve the opposition the other readings measured.
        if book_imbalance_read(order_flow, list(comps)):
            _book_val = float(np.clip(getattr(order_flow, "book_imbalance", 0.0), -1, 1))
            if math.isfinite(_book_val):
                of_dir += _book_val; n += 1
        if "trades" in comps:
            _cvd_val = {"rising": 1.0, "falling": -1.0, "flat": 0.0}.get(
                getattr(order_flow, "cvd_trend", "flat"), 0.0)
            if math.isfinite(_cvd_val):
                of_dir += _cvd_val; n += 1
        div = getattr(order_flow, "cvd_price_divergence", "none")
        if div == "bullish_div":
            of_dir += 1.0; n += 1
        elif div == "bearish_div":
            of_dir += -1.0; n += 1
        if n == 0:
            return 0.0, of_conf, 0.0
        of_dir /= n
        dir_sign = 1.0 if direction == Direction.LONG else -1.0
        opposition = max(0.0, -of_dir * dir_sign)
        return opposition, of_conf, of_dir

    @staticmethod
    def _ablated_voters() -> frozenset:
        """Voter names to mute this process (ABLATE_VOTERS env, comma-list).
        Cached on first read; re-read when the env value changes so an
        ablation sweep that sets it per-run picks up each new value."""
        raw = os.getenv("ABLATE_VOTERS", "")
        cache = getattr(Analyzer, "_ablate_cache", None)
        if cache is None or cache[0] != raw:
            parsed = frozenset(n.strip() for n in raw.split(",") if n.strip())
            Analyzer._ablate_cache = (raw, parsed)
            return parsed
        return cache[1]

    @staticmethod
    def _score_confluence(indicators: dict, regime: Regime, signal: MarketSignal,
                          order_flow=None, mtf_result=None, smart_money_score=None,
                          mode_config=None, sentiment_engine=None,
                          strategy_type: str = "swing",
                          breakdown: "Optional[list]" = None,
                          onchain_snapshot=None,
                          cross_asset_context=None,
                          voter_history: "Optional[Mapping[str, Sequence[Optional[float]]]]" = None) -> float:
        """
        Score agreement across indicators on a 0-1 scale.

        ``voter_history`` (optional, default None = no change) is the recent
        per-voter vote history ({voter name: aligned votes, None where the
        voter was absent}) from before THIS bar. When given, and
        CONFIG.confluence.family_cap_enabled is on, voters the history shows
        to be redundant with an earlier voter are scaled back (reduce-only);
        see bot/core/voter_correlation.py. A static scorer holds no state of
        its own, so the caller supplies the history; callers that do not
        (backtest, scan) score exactly as before.

        Each indicator votes bullish (+1), bearish (-1), or neutral (0).
        Confluence = |sum of votes| / number of voters.
        Higher = more agreement = more conviction.

        Integrates: technical indicators, order flow, MTF alignment,
        smart money signals, with strategy-mode-specific boosts.
        """
        votes: list[float] = []
        weights: list[float] = []
        # Indices (into votes/weights) of the mean-reversion OSCILLATOR family:
        # RSI, Bollinger %B, Stochastic, Fibonacci. They all read "price is
        # low/high in its recent range", so they co-fire and over-count one
        # signal. CONFIG.confluence can cap their combined weight (see below).
        mr_osc_idx: list[int] = []

        def _mark_mr_osc() -> None:
            mr_osc_idx.append(len(votes) - 1)

        # Phase B: named per-voter capture. `aw` appends the SAME weight as
        # before plus a parallel name, so votes/weights/confluence are
        # byte-identical; `names` lets a learner attribute outcomes to voters.
        names: list[str] = []

        # Phase B2: optional learned per-voter weight multiplier. Resolved once
        # per call. Default OFF (or no fitted learner) -> `_vw_mult` is None and
        # `aw` is byte-identical. When ON, each voter's weight is scaled by its
        # bounded ([0.5,1.5]) learned multiplier.
        _vw_mult = None
        if CONFIG.analyzer.voter_weight_learning_enabled:
            try:
                from bot.learning.voter_weights import get_voter_learner
                _lw = get_voter_learner()
                if _lw is not None and _lw.is_ready():
                    _vw_mult = _lw.multiplier
            except Exception:
                _vw_mult = None

        # Learned per-voter multiplier for the direct-append voter blocks
        # (OF/MTF/SM/divergence/sweep bypassed aw(), so the voter-weight
        # learner could never adjust them — audit fix).
        def _lw(weight: float, label: str) -> float:
            return weight * (_vw_mult(label) if _vw_mult is not None else 1.0)

        def aw(weight: float, name: str) -> None:
            if _vw_mult is not None:
                weight = weight * _vw_mult(name)
            weights.append(weight)
            names.append(name)

        # IMPROVEMENT #1: activate strategy-mode confluence boosts.
        # Each mode amplifies the weight of the factors that matter for it
        # (e.g. MEAN_REVERSION boosts rsi/bb/cvd-divergence). When no mode or
        # no boost is configured the factor is 1.0 — i.e. behaviour is
        # identical to before, so this can never silently change the default.
        boost_map: dict[str, float] = (
            mode_config.confluence_boost
            if (mode_config is not None and getattr(mode_config, "confluence_boost", None))
            else {}
        )

        def _boost(weight: float, label: str) -> float:
            return weight * boost_map.get(label, 1.0)

        # Dilution guard (audit fix #16): when ON, a voter whose input is
        # MISSING is skipped entirely (no weight appended) instead of casting
        # a 0-vote that inflates the denominator and compresses real signals
        # toward 0.5. A voter whose input is present-but-neutral still votes 0
        # — genuine neutrality is information; absence is not.
        _skip_missing = CONFIG.analyzer.voter_skip_missing_enabled

        # RSI vote (weight 1.5 — strong mean-reversion signal)
        if not (_skip_missing and "rsi" not in indicators):
            rsi = indicators.get("rsi", 50)
            if rsi < 30:
                votes.append(1.0)   # oversold → bullish
            elif rsi > 70:
                votes.append(-1.0)  # overbought → bearish
            elif rsi < 40:
                votes.append(0.3)
            elif rsi > 60:
                votes.append(-0.3)
            else:
                votes.append(0.0)
            aw(_boost(1.5, "rsi"), "rsi")
            _mark_mr_osc()

        # MACD vote (weight 1.0)
        if not (_skip_missing and "macd_histogram" not in indicators):
            macd_hist = indicators.get("macd_histogram", 0)
            if macd_hist > 0:
                votes.append(1.0)
            elif macd_hist < 0:
                votes.append(-1.0)
            else:
                votes.append(0.0)
            aw(1.0, "macd")

        # Bollinger %B vote (weight 1.0)
        if not (_skip_missing and "bb_pct_b" not in indicators):
            pct_b = indicators.get("bb_pct_b", 0.5)
            if pct_b < 0.2:
                votes.append(1.0)   # near lower band → bullish
            elif pct_b > 0.8:
                votes.append(-1.0)  # near upper band → bearish
            else:
                votes.append(0.0)
            aw(_boost(1.0, "bb_pct_b"), "bb_pct_b")
            _mark_mr_osc()

        # MFI vote (weight 0.9): volume-weighted RSI — same contrarian bands
        # as RSI but confirmed by money flow. Joins the MR-oscillator family
        # cap so it can't stack with RSI/stoch/BB beyond the family budget.
        if CONFIG.analyzer.mfi_voter_enabled and "mfi" in indicators:
            mfi = indicators["mfi"]
            _mfi_vote = None
            if mfi < 20:
                _mfi_vote = 1.0
            elif mfi > 80:
                _mfi_vote = -1.0
            elif mfi < 35:
                _mfi_vote = 0.5
            elif mfi > 65:
                _mfi_vote = -0.5
            # Skip-don't-dilute (audit #16): the neutral 35-65 band casts NO
            # vote. Voting 0 at weight 0.9 on nearly every bar dragged the
            # confluence toward 0.5 across the board and starved the 0.55
            # confidence gate (measured: 44 -> ~10 trades).
            if _mfi_vote is not None:
                votes.append(_mfi_vote)
                aw(_boost(0.9, "mfi"), "mfi")
                _mark_mr_osc()

        # Volume spike vote (weight 0.8 — confirms directional moves). The
        # bar-level spike (last closed bar >= 2x SMA-20 volume) is the live
        # trigger; the scanner's rolling-24h flag is kept as a secondary OR
        # (it essentially never fires between 5-minute scans — audit fix).
        # With the dilution guard on, "no spike" is skipped rather than
        # voting 0 on every quiet bar.
        _bar_spike = (CONFIG.analyzer.vol_spike_bar_vote_enabled
                      and bool(indicators.get("vol_spike_bar")))
        if _bar_spike or signal.volume_spike:
            # Spike confirms the direction of the move: bar direction for the
            # bar-level spike, 24h change for the scanner flag.
            if _bar_spike:
                votes.append(float(indicators.get("vol_spike_bar_dir", 1)))
                aw(0.8, "volume_spike")
            else:
                # A SPIKE WITH NO DIRECTION IS NOT A BEARISH SPIKE. This read
                # `1.0 if (signal.change_pct_24h or 0) > 0 else -1.0`, so a
                # 24h change of 0 cast a full-weight BEARISH vote — and 0 is
                # what this field holds both when the market is genuinely flat
                # and when the exchange sent no `percentage` at all
                # (`float(ticker.get("percentage", 0) or 0)` at the scanner).
                #
                # Both of those mean the same thing for a DIRECTION question:
                # the spike points nowhere. Neither is evidence of a fall.
                # That is why this needs no Optional plumbing to be correct —
                # absent and flat deserve the same answer here.
                _chg = signal.change_pct_24h or 0.0
                if _chg != 0.0:
                    votes.append(1.0 if _chg > 0 else -1.0)
                    aw(0.8, "volume_spike")
                elif not _skip_missing:
                    # Same policy the RSI/MACD/BB voters already follow: skip
                    # when configured to, otherwise vote neutral. Never invent
                    # a side.
                    votes.append(0.0)
                    aw(0.8, "volume_spike")
        elif not _skip_missing:
            votes.append(0.0)
            aw(0.8, "volume_spike")

        # ADX trend strength vote (weight 0.7)
        if not (_skip_missing and "adx" not in indicators):
            adx = indicators.get("adx", 0)
            if adx > 30:
                votes.append(1.0 if indicators.get("plus_di", 0) > indicators.get("minus_di", 0) else -1.0)
            elif adx > 20:
                votes.append(0.3 if indicators.get("plus_di", 0) > indicators.get("minus_di", 0) else -0.3)
            else:
                votes.append(0.0)
            aw(0.7, "adx")

        # VWAP vote (weight 0.5 — institutional bias; optional slope damping)
        vwap = indicators.get("vwap")
        if vwap is not None:
            if signal.price > vwap * 1.005:
                vwap_vote = 1.0   # above VWAP → bullish
            elif signal.price < vwap * 0.995:
                vwap_vote = -1.0  # below VWAP → bearish
            else:
                vwap_vote = 0.0
            # Dampen a bias that fights the VWAP's own slope (gated). When the
            # flag is off or no slope is available this is a no-op, so the vote
            # stays byte-identical to the legacy above/below read.
            if CONFIG.analyzer.vwap_slope_vote_enabled:
                from bot.core.vwap import slope_adjusted_vote
                vwap_vote = slope_adjusted_vote(vwap_vote, indicators.get("vwap_slope_pct"))
            votes.append(vwap_vote)
            aw(0.5, "vwap")

        # VWAP band mean-reversion vote (weight 0.6 — volatility-adaptive
        # extremes). Only appended when it actually fires (price at a ±1σ/±2σ
        # band in a range/chop regime), so a neutral read never dilutes the
        # confluence denominator. Gated, default ON.
        if CONFIG.analyzer.vwap_bands_vote_enabled:
            from bot.core.ta_utils import Regime as _Regime
            from bot.core.vwap import band_reversion_signal
            _in_range = regime in (_Regime.RANGE, _Regime.CHOP)
            band_vote = band_reversion_signal(signal.price, indicators, _in_range)
            if band_vote != 0.0:
                votes.append(band_vote)
                aw(0.6, "vwap_bands")

        # OBV trend vote (weight 0.6 — volume confirms price trend)
        # Guard: only vote when obv_trend is present to keep votes/weights aligned
        obv_trend = indicators.get("obv_trend")
        # A FLAT OBV abstains: it is no volume evidence either way, and a 0.0
        # vote at weight 0.6 still pulls the confluence to the middle.
        if obv_trend is not None and obv_trend != "flat":
            if obv_trend == "rising":
                votes.append(1.0)
            elif obv_trend == "falling":
                votes.append(-1.0)
            else:
                votes.append(0.0)
            aw(0.6, "obv")

        # Candlestick pattern vote (weight 0.8 — price action signal). With
        # the strength flag on (audit fix #14) the vote is the NET pattern
        # strength (three-candle formations outrank single bars) instead of a
        # raw key count where a lone hammer equalled three white soldiers.
        bull_count = indicators.get("candle_bullish_count", 0)
        bear_count = indicators.get("candle_bearish_count", 0)
        _bull_s = indicators.get("candle_bullish_strength")
        _bear_s = indicators.get("candle_bearish_strength")
        if (CONFIG.analyzer.candle_strength_vote_enabled
                and _bull_s is not None and _bear_s is not None
                and (_bull_s > 0 or _bear_s > 0)):
            _net = (_bull_s - _bear_s) / max(_bull_s + _bear_s, 1e-9)
            votes.append(max(-1.0, min(1.0, _net)))
            aw(0.8 if abs(_net) > 1e-9 else 0.4, "candlestick")
        elif bull_count > bear_count:
            votes.append(1.0)
            aw(0.8, "candlestick")
        elif bear_count > bull_count:
            votes.append(-1.0)
            aw(0.8, "candlestick")
        elif bull_count > 0 or bear_count > 0:
            votes.append(0.0)
            aw(0.4, "candlestick")

        # Cross-degree candlestick vote (gated, default off). One bounded
        # vote from the all-timeframes candle map: degree agreement (15m/1h/
        # 4h/1d, higher degrees weighted more) votes its signed strength.
        # Dead-zone below |0.05| so mixed/neutral maps never vote.
        _cmtf = indicators.get("candle_mtf")
        if _cmtf and abs(float(_cmtf.get("alignment", 0.0) or 0.0)) > 0.05:
            _calign = max(-1.0, min(1.0, float(_cmtf["alignment"])))
            votes.append(_calign)
            aw(_boost(0.5, "candles_mtf"), "candles_mtf")

        # Fibonacci zone vote (weight 0.5 — mean-reversion near key levels).
        # Direction-aware (audit fix #4): the zone means "how deep price has
        # retraced the dominant leg", so its trade meaning flips with the leg:
        # up-leg deep retrace = bullish bounce; down-leg deep retrace (price
        # bounced far up a downtrend) = bearish continuation. Symmetric votes
        # replace the old always-bullish framing.
        fib_zone = indicators.get("fib_zone")
        fib_trend = indicators.get("fib_trend", "up")
        _fib_sign = 1.0 if fib_trend == "up" else -1.0
        _fib_before = len(votes)
        if fib_zone in ("618_786", "below_786"):
            votes.append(1.0 * _fib_sign)   # deep retracement of the leg
            aw(0.5, "fibonacci")
        elif fib_zone == "500_618":
            votes.append(0.5 * _fib_sign)   # moderate retracement
            aw(0.5, "fibonacci")
        elif fib_zone == "above_236":
            votes.append(-0.3 * _fib_sign)  # barely retraced → fade the leg end
            aw(0.5, "fibonacci")
        elif fib_zone is not None:
            votes.append(0.0)
            aw(0.3, "fibonacci")
        if len(votes) > _fib_before:
            _mark_mr_osc()

        # Chart patterns voter (weight 0.7 — geometric patterns from chart_patterns.py)
        # Votes based on bullish vs bearish pattern count, scaled by confidence
        geo_bull_w = indicators.get("chart_patterns_bullish_weight", 0)
        geo_bear_w = indicators.get("chart_patterns_bearish_weight", 0)
        geo_total = geo_bull_w + geo_bear_w
        if geo_total > 0:
            # Net vote scaled by imbalance: ranges from -1 to +1
            geo_vote = (geo_bull_w - geo_bear_w) / geo_total
            votes.append(geo_vote)
            # Scale weight by the number of patterns AGREEING with the net
            # vote (audit fix: counting both sides let contradictory patterns
            # from one structure INCREASE conviction weight).
            if geo_vote > 0:
                geo_count = indicators.get("chart_patterns_bullish_count", 0)
            elif geo_vote < 0:
                geo_count = indicators.get("chart_patterns_bearish_count", 0)
            else:
                geo_count = 1
            scaled_weight = min(1.0, 0.7 * min(max(geo_count, 1), 3))  # cap at 3 patterns
            aw(scaled_weight, "chart_patterns")

        # ── Divergence Scanner voter ──
        div_votes = indicators.get("_div_votes")
        div_weights = indicators.get("_div_weights")
        if div_votes and div_weights:
            votes.extend(div_votes)
            # Sub-labels (dark flag — tuning audit): the ablation priced only
            # the WHOLE divergence voter; per-indicator labels
            # (divergence_rsi/macd/obv) let the harness and the weight
            # learner attribute each source. OFF keeps the legacy single
            # label byte-identical.
            _dlabels = indicators.get("_div_labels")
            if (getattr(CONFIG.analyzer, "divergence_sublabels_enabled", False)
                    and _dlabels and len(_dlabels) == len(div_weights)):
                weights.extend(_lw(w, _dlabels[i]) for i, w in enumerate(div_weights))
                names.extend(_dlabels)
            else:
                weights.extend(_lw(w, "divergence") for w in div_weights)
                names.extend(["divergence"] * len(div_weights))

        # ── Volume Profile voter ──
        vp = indicators.get("_vp_result")
        _vp_deferred = None
        if vp is not None:
            if getattr(CONFIG.analyzer, "vp_twopass_direction_enabled", False):
                # Two-pass fix (dark flag — tuning audit): the running-sum
                # direction below depends on voter ORDER and flips
                # arbitrarily near net-zero. Deferring the VP vote until
                # every other voter has registered reads the FULL electorate.
                _vp_deferred = vp
            else:
                try:
                    # Direction-aware VP votes (audit: the richer
                    # volume_profile_to_confluence was dead code while this path
                    # used a crude above/below-POC bias that ignored VAH/VAL and
                    # the momentum-vs-contrarian split). Direction approximated
                    # from the running vote sum, same convention as the
                    # supply/demand voter below.
                    from bot.core.volume_profile import volume_profile_to_confluence
                    _pre = sum(v * w for v, w in zip(votes, weights))
                    vp_v, vp_w = volume_profile_to_confluence(
                        vp, "LONG" if _pre >= 0 else "SHORT")
                    votes.extend(vp_v)
                    weights.extend(_lw(w, "volume_profile") for w in vp_w)
                    names.extend(["volume_profile"] * len(vp_w))
                except Exception as _vp_exc:
                    logger.warning("Volume profile confluence vote failed: %s", _vp_exc)

        # Stochastic voter (weight 1.2 — momentum + mean-reversion)
        stoch_k = indicators.get("stoch_k")
        stoch_d = indicators.get("stoch_d")
        if stoch_k is not None and stoch_d is not None:
            stoch_vote = 0.0
            if stoch_k < 20 and stoch_d < 20:
                stoch_vote = 1.0   # oversold → bullish
            elif stoch_k > 80 and stoch_d > 80:
                stoch_vote = -1.0  # overbought → bearish
            elif indicators.get("stoch_cross_up"):
                stoch_vote = 0.7   # bullish crossover
            elif indicators.get("stoch_cross_down"):
                stoch_vote = -0.7  # bearish crossover
            elif indicators.get("stoch_bull_div"):
                stoch_vote = 0.8   # bullish divergence
            elif indicators.get("stoch_bear_div"):
                stoch_vote = -0.8  # bearish divergence
            elif stoch_k < 40:
                stoch_vote = 0.3
            elif stoch_k > 60:
                stoch_vote = -0.3
            votes.append(stoch_vote)
            aw(_boost(1.2, "stoch"), "stoch")
            _mark_mr_osc()

        # Donchian Channel voter (weight 1.0 — Turtle Breakout)
        dc_breakout_high = indicators.get("dc_breakout_high", False)
        dc_breakout_low = indicators.get("dc_breakout_low", False)
        dc_position = indicators.get("dc_position")
        if dc_position is not None:
            dc_vote = 0.0
            if dc_breakout_high:
                dc_vote = 1.0    # 20-bar high breakout → strong bullish
            elif dc_breakout_low:
                dc_vote = -1.0   # 20-bar low breakout → strong bearish
            elif dc_position > 0.8:
                dc_vote = 0.5    # near top of channel
            elif dc_position < 0.2:
                dc_vote = -0.5   # near bottom of channel
            # Boost if 55-period confirms
            if indicators.get("dc55_breakout_high"):
                dc_vote = min(1.0, dc_vote + 0.3)
            elif indicators.get("dc55_breakout_low"):
                dc_vote = max(-1.0, dc_vote - 0.3)
            votes.append(dc_vote)
            aw(_boost(1.0, "donchian"), "donchian")

        # Reversal signal voter (weight 0.9 — pin bars, inside bars, capitulation)
        rev_vote = 0.0
        rev_has_signal = False
        if indicators.get("pin_bar_bullish"):
            rev_vote += 0.7
            rev_has_signal = True
        if indicators.get("pin_bar_bearish"):
            rev_vote -= 0.7
            rev_has_signal = True
        if indicators.get("capitulation_sell"):
            rev_vote += 0.9  # capitulation selling = contrarian bullish
            rev_has_signal = True
        if indicators.get("capitulation_buy"):
            rev_vote -= 0.9  # euphoric buying = contrarian bearish
            rev_has_signal = True
        if indicators.get("inside_bar"):
            # Inside bar: neutral, but indicates compression → breakout coming
            rev_has_signal = True
        if rev_has_signal:
            votes.append(max(-1.0, min(1.0, rev_vote)))
            aw(_boost(0.9, "reversal"), "reversal")

        # Wyckoff phase voter (weight 0.8 — accumulation/distribution cycle)
        wyckoff = indicators.get("wyckoff_pattern")
        if wyckoff:
            w_signal = wyckoff.get("signal", "neutral")
            w_conf = wyckoff.get("confidence", 0.5)
            if w_signal == "bullish":
                votes.append(w_conf)
                aw(0.8, "wyckoff")
            elif w_signal == "bearish":
                votes.append(-w_conf)
                aw(0.8, "wyckoff")
            else:
                votes.append(0.0)
                aw(0.4, "wyckoff")

        # Harmonic pattern voter (weight 0.75 — Gartley/Butterfly/Bat/Crab)
        harmonic = indicators.get("harmonic_pattern")
        if harmonic:
            h_signal = harmonic.get("signal", "neutral")
            h_conf = harmonic.get("confidence", 0.5)
            if h_signal == "bullish":
                votes.append(h_conf)
                aw(0.75, "harmonic")
            elif h_signal == "bearish":
                votes.append(-h_conf)
                aw(0.75, "harmonic")
            else:
                votes.append(0.0)
                aw(0.35, "harmonic")

        # Elliott Wave voters — separate votes for each wave type detected.
        # Impulse (strongest trend signal), Corrective (context), Diagonal (reversal),
        # WXY (extended consolidation). Each gets its own weight so multiple wave
        # structures reinforce rather than overwrite each other.
        _elliott_types = [
            ("elliott_impulse", 0.75, "ew_impulse"),      # 5-wave impulse = strong trend
            ("elliott_corrective", 0.60, "ew_corrective"), # ABC correction = context
            ("elliott_diagonal", 0.65, "ew_diagonal"),     # diagonal = reversal warning
            ("elliott_wxy", 0.55, "ew_wxy"),               # complex correction = consolidation
        ]
        # Wave-position action multiplier (gated, default off): scale each EW
        # voter's weight by where in the wave structure we are. A terminal wave
        # 5 / ending diagonal returns a <1 multiplier so it stops adding trend
        # conviction; a wave-3/4 pullback returns >1. Off → multiplier is 1.0
        # for every pattern, so the vote weights are byte-identical to before.
        _ew_action_on = CONFIG.analyzer.elliott_wave_action_enabled
        _wave_action = None
        if _ew_action_on:
            try:
                from bot.core.elliott import wave_action as _wave_action
            except Exception:
                _wave_action = None
        for ew_key, ew_weight, ew_label in _elliott_types:
            ew = indicators.get(ew_key)
            if ew:
                e_signal = ew.get("signal", "neutral")
                e_conf = ew.get("confidence", 0.5)
                _amult = 1.0
                _flip = False
                if _wave_action is not None:
                    try:
                        _act = _wave_action(ew)
                        _amult = float(_act.get("weight_mult", 1.0))
                        # Audit fix: a COMPLETED corrective (ABC / WXY) is
                        # labeled with the correction's own direction, but the
                        # doctrine ("correction complete — trend resumes",
                        # bias "with" the prior trend) means the tradeable
                        # signal is the RESUMPTION — the opposite direction.
                        # The old code took only weight_mult and cast the vote
                        # exactly backwards for these two voters.
                        if (ew_label in ("ew_corrective", "ew_wxy")
                                and _act.get("bias") == "with"
                                and _act.get("action") == "enter"):
                            _flip = True
                    except Exception:
                        _amult = 1.0
                if e_signal == "bullish":
                    votes.append(-e_conf if _flip else e_conf)
                    aw(_boost(ew_weight, ew_label) * _amult, ew_label)
                elif e_signal == "bearish":
                    votes.append(e_conf if _flip else -e_conf)
                    aw(_boost(ew_weight, ew_label) * _amult, ew_label)
                else:
                    votes.append(0.0)
                    aw(0.25, ew_label)

        # Legacy fallback: if no typed Elliott found, use generic key
        if not any(indicators.get(k) for k, _, _ in _elliott_types):
            elliott = indicators.get("elliott_pattern")
            if elliott:
                e_signal = elliott.get("signal", "neutral")
                e_conf = elliott.get("confidence", 0.5)
                if e_signal == "bullish":
                    votes.append(e_conf)
                    aw(0.65, "elliott")
                elif e_signal == "bearish":
                    votes.append(-e_conf)
                    aw(0.65, "elliott")
                else:
                    votes.append(0.0)
                    aw(0.3, "elliott")

        # Cross-degree Elliott alignment vote (gated, default off). One
        # bounded vote from the all-timeframes wave map: agreement of nested
        # degrees (15m/1h/4h/1d, higher degrees weighted more) votes its
        # signed strength; a terminal 4h/1d structure (wave 5 / ending
        # diagonal) HALVES the weight — degree agreement into higher-degree
        # exhaustion is precisely where trend-continuation entries die.
        _ew_mtf = indicators.get("elliott_mtf")
        if _ew_mtf and abs(float(_ew_mtf.get("alignment", 0.0) or 0.0)) > 0.05:
            _align = max(-1.0, min(1.0, float(_ew_mtf["alignment"])))
            _w_align = 0.6
            if _ew_mtf.get("higher_degree_terminal"):
                _w_align *= 0.5
            votes.append(_align)
            aw(_boost(_w_align, "ew_mtf_align"), "ew_mtf_align")

        # Order flow votes (if available)
        if order_flow is not None:
            of_votes, of_weights, of_labels = OrderFlowAnalyzer.to_confluence_votes(order_flow)
            votes += of_votes
            weights += [_lw(_boost(w, l), l) for w, l in zip(of_weights, of_labels)]
            names.extend(of_labels)

        # Multi-timeframe votes (if available)
        if mtf_result is not None:
            mtf_votes, mtf_weights, mtf_labels = MTFConfluence.to_confluence_votes(mtf_result)
            votes += mtf_votes
            weights += [_lw(_boost(w, l), l) for w, l in zip(mtf_weights, mtf_labels)]
            names.extend(mtf_labels)

        # Smart money votes (if available)
        if smart_money_score is not None:
            sm_votes, sm_weights, sm_labels = SmartMoneyEngine.to_confluence_votes(smart_money_score)
            # Per-strategy-type weight adjustment for smart money signals
            sm_weight_mult = CONFIG.strategy_types.get_smart_money_weight(strategy_type)
            votes += sm_votes
            weights += [_lw(_boost(w * sm_weight_mult, l), l) for w, l in zip(sm_weights, sm_labels)]
            names.extend(sm_labels)

        # Sentiment voter
        if sentiment_engine is not None:
            try:
                sentiment_votes = sentiment_engine.to_confluence_votes()
                for _name, vote_val, vote_weight in sentiment_votes:
                    # Dilution guard (audit fix #16): a present-but-dataless
                    # sentiment engine returns a 0.0 vote — skip it rather
                    # than diluting the denominator at weight 0.6.
                    if _skip_missing and vote_val == 0.0:
                        continue
                    votes.append(vote_val)
                    aw(vote_weight, "sentiment")
            except Exception as _sent_exc:
                logger.warning("Sentiment engine vote failed: %s", _sent_exc)

        # On-chain flow voter (PR JJ) — present only when the gated provider
        # (ONCHAIN_ENABLED BYOK or ONCHAIN_FLOW_ENABLED keyless) produced a
        # snapshot upstream; a dataless snapshot votes nothing.
        if onchain_snapshot is not None:
            try:
                for _oc_name, _oc_vote, _oc_weight in onchain_snapshot.to_confluence_votes():
                    votes.append(_oc_vote)
                    aw(_oc_weight, _oc_name)
            except Exception as _oc_exc:
                logger.warning("On-chain vote failed: %s", _oc_exc)

        # Cross-asset regime voter — present only when the caller resolved a
        # context (gated by CROSS_ASSET_VOTER_ENABLED, default OFF). Macro
        # evidence from related markets: regime (risk_on/off/rotation),
        # DXY-proxy dollar wind, ETH/BTC alt-season — direction-aware per
        # symbol (BTC vs alt). A dataless context votes nothing (dilution
        # guard); the tracker's post-score confidence/size adjustments are a
        # separate, always-on mechanism — see the config note.
        if cross_asset_context is not None:
            try:
                for _ca_name, _ca_vote, _ca_weight in cross_asset_context.to_confluence_votes(
                        str(signal.symbol)):
                    votes.append(_ca_vote)
                    aw(_ca_weight, _ca_name)
            except Exception as _ca_exc:
                logger.warning("Cross-asset vote failed: %s", _ca_exc)

        # Volume Profile POC-magnet voter
        poc_price = indicators.get("poc_price", 0)
        atr = indicators.get("atr", 0)
        if poc_price > 0 and atr > 0:
            price = signal.price
            magnet = poc_magnet_signal(price, poc_price, atr)
            if magnet and magnet.get("direction"):
                poc_vote = 0.5 if magnet["direction"] == "pull_up" else -0.5
                poc_vote *= magnet.get("strength", 0.5)
                votes.append(poc_vote)
                aw(0.6, "poc_magnet")

        # Liquidity Sweep voter (weight up to 1.2 — high-probability reversal)
        sweep_v = indicators.get("_sweep_votes")
        sweep_w = indicators.get("_sweep_weights")
        if sweep_v and sweep_w:
            votes.extend(sweep_v)
            weights.extend(_lw(w, "liquidity_sweep") for w in sweep_w)
            names.extend(["liquidity_sweep"] * len(sweep_w))
        else:
            # Fallback (audit: detected-then-dropped): the chart-pattern
            # sweep detector was excluded from the aggregate because sweeps
            # have a dedicated voter — but when the dedicated module found
            # nothing, its evidence vanished entirely. Vote it here under the
            # SAME name so the pattern family cap treats it as one sweep
            # source and the two can never stack.
            _cs = indicators.get("chart_sweep")
            if _cs and _cs.get("signal") in ("bullish", "bearish"):
                votes.append(1.0 if _cs["signal"] == "bullish" else -1.0)
                aw(_lw(0.6 * float(_cs.get("confidence", 0.5)),
                       "liquidity_sweep"), "liquidity_sweep")

        # Fibonacci extensions voter (audit: detected-then-dropped). The
        # detector fires when an impulse + retracement projects extension
        # targets ahead — a mild continuation vote in the impulse direction,
        # weighted by the detector's own confidence. Skip-don't-dilute.
        _fx = indicators.get("fib_extensions")
        if _fx and _fx.get("signal") in ("bullish", "bearish"):
            votes.append(1.0 if _fx["signal"] == "bullish" else -1.0)
            aw(_lw(0.4 * float(_fx.get("confidence", 0.6)) / 0.6,
                   "fib_extension"), "fib_extension")

        # Smart-money-concept voters (audit Tier 3, default ON):
        #   fvg      — nearest UNFILLED fair value gap within 1 ATR acts as a
        #              magnet/support (bullish gap below) or resistance.
        #   premium_discount — lean toward value in the dealing range: deep
        #              discount (<0.25) is bullish, deep premium (>0.75)
        #              bearish; the middle votes nothing.
        _smc = indicators.get("_smc")
        if _smc:
            if _smc.get("fvg_weight"):
                votes.append(_smc["fvg_vote"])
                aw(_boost(_smc["fvg_weight"], "fvg"), "fvg")
            _pd = _smc.get("premium_discount")
            if _pd is not None and (_pd <= 0.25 or _pd >= 0.75):
                votes.append(1.0 if _pd <= 0.25 else -1.0)
                aw(_boost(0.5, "premium_discount"), "premium_discount")

        # Supply/Demand Zone voter
        sd_zones = indicators.get("_sd_zones")
        if sd_zones:
            try:
                # Need to determine trade direction from current votes
                pre_sum = sum(v * w for v, w in zip(votes, weights))
                approx_dir = "LONG" if pre_sum >= 0 else "SHORT"
                sd_v, sd_w = zones_to_confluence(sd_zones, signal.price, approx_dir)
                votes.extend(sd_v)
                # _lw: learned-weight coverage — every direct-append voter
                # must pass through the multiplier or the learner has a hole.
                weights.extend(_lw(w, "supply_demand") for w in sd_w)
                names.extend(["supply_demand"] * len(sd_w))
            except Exception as _sd_exc:
                logger.warning("Supply/demand zone confluence vote failed: %s", _sd_exc)

        # Volatility Squeeze voter (boost for fired squeeze)
        squeeze_sig = indicators.get("_squeeze_signal")
        if squeeze_sig is not None and hasattr(squeeze_sig, 'squeeze_fired') and squeeze_sig.squeeze_fired:
            sq_vote = 0.8 if squeeze_sig.fire_direction == "bullish" else -0.8
            votes.append(sq_vote)
            aw(0.9, "squeeze")
        elif squeeze_sig is not None and hasattr(squeeze_sig, 'is_squeezing') and squeeze_sig.is_squeezing:
            # Currently squeezing — breakout imminent, mild directional bias from momentum
            if hasattr(squeeze_sig, 'momentum'):
                sq_vote = 0.3 if squeeze_sig.momentum > 0 else -0.3
                votes.append(sq_vote)
                aw(0.5, "squeeze")

        # EMA ribbon voter
        ema9 = indicators.get("ema_9")
        ema21 = indicators.get("ema_21")
        if ema9 is not None and ema21 is not None:
            if ema9 > ema21:
                votes.append(0.6)
                aw(0.5, "ema_ribbon")
            elif ema9 < ema21:
                votes.append(-0.6)
                aw(0.5, "ema_ribbon")
            else:
                votes.append(0.0)
                aw(0.5, "ema_ribbon")

        # Keltner squeeze voter (volatility compression = breakout imminent)
        squeeze = indicators.get("kc_squeeze", False)
        if squeeze:
            # Squeeze detected — direction from MACD histogram
            macd_hist_val = indicators.get("macd_histogram", 0)
            if macd_hist_val > 0:
                votes.append(0.5)
                aw(0.7, "keltner")
            elif macd_hist_val < 0:
                votes.append(-0.5)
                aw(0.7, "keltner")
            else:
                votes.append(0.0)
                aw(0.7, "keltner")

        # Taker buy/sell imbalance voter
        taker_buy_ratio = indicators.get("taker_buy_ratio", 0.5)
        if taker_buy_ratio > 0.55:
            votes.append(0.5)
            aw(0.5, "taker")
        elif taker_buy_ratio < 0.45:
            votes.append(-0.5)
            aw(0.5, "taker")

        # IMPROVEMENT #1: boosts are now applied inline at each voter via
        # _boost(weight, label) using the labels the sub-engines return.

        # LB-2 FIX: votes/weights must be aligned before computation.
        # zip() silently truncates to the shorter list, hiding mismatches.
        if len(votes) != len(weights):
            raise ValueError(
                f"Confluence votes/weights desync: {len(votes)} votes vs {len(weights)} weights"
            )

        # Deferred VP vote (two-pass flag): the complete electorate is in, so
        # the momentum-vs-contrarian direction is order-independent.
        if _vp_deferred is not None:
            try:
                from bot.core.volume_profile import volume_profile_to_confluence
                _pre = sum(v * w for v, w in zip(votes, weights))
                vp_v, vp_w = volume_profile_to_confluence(
                    _vp_deferred, "LONG" if _pre >= 0 else "SHORT")
                votes.extend(vp_v)
                weights.extend(_lw(w, "volume_profile") for w in vp_w)
                names.extend(["volume_profile"] * len(vp_w))
            except Exception as _vp_exc:
                logger.warning("Volume profile confluence vote failed: %s", _vp_exc)

        # ── Mean-reversion oscillator de-correlation (CONFIG.confluence) ──
        # RSI/%B/Stoch/Fib co-fire on the same "price low/high in range" signal.
        # Cap the COMBINED weight of the ones that ACTUALLY cast a directional
        # vote so a cluster of correlated oscillators counts as ~one strong voter
        # instead of inflating confluence as four independent confirmations.
        # Only the actively-voting members are considered (a lone signalling
        # oscillator over-counts nothing, so it is never penalised), and the cap
        # only ever REDUCES weight.
        if CONFIG.confluence.family_cap_enabled:
            active = [i for i in mr_osc_idx if abs(votes[i]) > 1e-9]
            if len(active) > 1:
                fam_weight = sum(weights[i] for i in active)
                cap = CONFIG.confluence.mr_oscillator_weight_cap
                if fam_weight > cap > 0:
                    scale = cap / fam_weight
                    for i in active:
                        weights[i] *= scale

            # PATTERN family cap (audit fix #12 extension): candlesticks,
            # geometric patterns, reversal bars, Wyckoff, harmonics and the
            # Elliott voters all read the same price STRUCTURE and can co-fire
            # up to ~7 combined weight. Same rule: only actively-voting
            # members, cap only ever reduces.
            _PATTERN_FAMILY = {
                "candlestick", "chart_patterns", "reversal", "wyckoff",
                "harmonic", "ew_impulse", "ew_corrective", "ew_diagonal",
                "ew_wxy", "elliott", "liquidity_sweep",
            }
            if len(names) == len(votes):
                p_active = [i for i, n in enumerate(names)
                            if n in _PATTERN_FAMILY and abs(votes[i]) > 1e-9]
                if len(p_active) > 1:
                    p_weight = sum(weights[i] for i in p_active)
                    p_cap = CONFIG.confluence.pattern_weight_cap
                    if p_weight > p_cap > 0:
                        p_scale = p_cap / p_weight
                        for i in p_active:
                            weights[i] *= p_scale

        # STRUCTURE + AGGRESSION family caps (audit: BOS double-count,
        # taker/CVD double-count). Same reduce-only discipline as the pattern
        # cap: mtf structure voters describe one structural fact from several
        # angles, and taker + of_cvd_trend are the same buy/sell aggression
        # read from two data sources — cap each family so correlated votes
        # can't stack past a single strong voter's budget.
        if len(names) == len(votes) == len(weights):
            for _fam, _cap in ((("mtf_structure", "mtf_bos", "mtf_choch",
                                 "mtf_alignment"), 1.5),
                               (("taker", "of_cvd_trend", "of_cvd_divergence"),
                                1.0)):
                _active = [i for i, n in enumerate(names)
                           if n in _fam and abs(votes[i]) > 1e-9]
                if len(_active) > 1:
                    _wsum = sum(weights[i] for i in _active)
                    if _wsum > _cap:
                        _scale = _cap / _wsum
                        for i in _active:
                            weights[i] *= _scale

        # MEASURED voter de-correlation: the hand-written families above miss
        # pairs that merely MOVE together (RSI/OBV, MACD/VWAP ...). With a
        # vote history supplied, scale back the later of any two actively
        # voting voters whose history correlation exceeds the voter threshold
        # and which echo each other again on this bar. Reduce-only; an
        # unmeasurable pair (short/constant/missing history) is untouched.
        # `breakdown` below shows the scaled weights.
        if (voter_history and CONFIG.confluence.family_cap_enabled
                and CONFIG.confluence.voter_decorrelation_enabled
                and len(names) == len(votes) == len(weights)):
            try:
                from bot.core.voter_correlation import redundancy_scales
                _by_name: dict[str, list[int]] = {}
                for _i, _n in enumerate(names):
                    _by_name.setdefault(_n, []).append(_i)
                _cur = {_n: sum(votes[_i] for _i in _ix) / len(_ix)
                        for _n, _ix in _by_name.items()}
                _scales = redundancy_scales(
                    list(_by_name), _cur, voter_history,
                    float(CONFIG.confluence.voter_max_correlation))
                for _n, _s in _scales.items():
                    if 0.0 < _s < 1.0:
                        for _i in _by_name[_n]:
                            weights[_i] *= _s
            except Exception as _vc_exc:
                logger.warning("Voter de-correlation skipped: %s",
                               type(_vc_exc).__name__)

        # Voter ablation hook (measurement only; default no-op). ABLATE_VOTERS
        # is a comma-list of voter names whose weight is zeroed here, so the
        # ablation harness can measure each voter's marginal out-of-sample
        # contribution (drop-one) without touching any voter's code. Empty/
        # unset → byte-identical to normal scoring. Parsed once and cached.
        _ablate = Analyzer._ablated_voters()
        if _ablate and len(names) == len(weights):
            for i, n in enumerate(names):
                if n in _ablate:
                    weights[i] = 0.0

        # Phase B: emit the named per-voter breakdown (best-effort; only when
        # fully aligned). Does not affect the confluence value.
        if breakdown is not None and len(names) == len(votes) == len(weights):
            breakdown.extend((names[i], votes[i], weights[i]) for i in range(len(votes)))

        # Weighted confluence
        total_weight = sum(weights)
        if total_weight == 0:
            return 0.5

        weighted_sum = sum(v * w for v, w in zip(votes, weights))
        # Normalize to [0, 1]: -total_weight → 0, +total_weight → 1
        confluence = (weighted_sum / total_weight + 1) / 2

        # Cross-layer confirmation bonus (gated, default OFF — measured). The
        # weighted average captures vote MAGNITUDE but not BREADTH: three
        # independent families each nudging +0.5 average to the same net
        # contribution as one strong vote, yet three independent confirmations
        # are more robust. When >=2 distinct families (liquidity / price-action
        # / structure / order-flow) agree with the net direction, nudge a
        # small bounded amount toward it. The family caps already prevent
        # SAME-concept stacking, so this can't re-introduce double-count.
        if (CONFIG.analyzer.cross_layer_confirmation_enabled
                and len(names) == len(votes) and abs(confluence - 0.5) > 1e-6):
            net_dir = 1.0 if confluence > 0.5 else -1.0
            _fam_map = {
                "liquidity": ("liquidity_sweep",),
                "price_action": ("candlestick", "reversal", "chart_patterns"),
                "structure": ("mtf_bos", "mtf_structure", "mtf_choch"),
                "order_flow": ("of_cvd_trend", "of_book_imbalance",
                               "of_whale_bias", "taker"),
            }
            agreeing = 0
            for _members in _fam_map.values():
                fam_vote = sum(votes[i] for i, n in enumerate(names)
                               if n in _members)
                if fam_vote * net_dir > 1e-9:
                    agreeing += 1
            if agreeing >= 2:
                # +0.03 per agreeing family beyond the first, capped at +0.09.
                bonus = min(0.09, 0.03 * (agreeing - 1)) * net_dir
                confluence += bonus

        return round(max(0.0, min(1.0, confluence)), 4)

    # -- LLM Reasoning --

    async def _llm_thesis(self, signal: MarketSignal, indicators: dict, order_flow=None, is_admin: bool = False, user_id=None, user_tier=None, as_of=None, background: bool = False, why: Optional[dict] = None, _shadow: bool = False) -> Optional[dict]:
        """Ask the LLM for a directional call with reasoning.

        ``why``, when given, is filled whenever this answers None, so the
        caller can say which of two different facts it was: the rule engine
        found no directional bias (``kind="neutral"``, with the ``source``
        that sent the call to the rules), or the model's reply could not be
        read (``kind="unread"``, with the ``field`` that failed).

        Token optimization pipeline:
          1. Semantic cache check -- return cached response if available
          2. Adaptive frequency -- skip LLM for quiet markets
          3. Tiered pipeline -- route to rules/mini/full based on signal quality
          4. Budget guards -- fall back to rules if limits exceeded
          5. LLM call with rate limiting
          6. Cache the response for future use
        """
        # Offline thesis hook (backtest parity): when set, replay a recorded LLM
        # thesis deterministically instead of calling the network, so the
        # backtest exercises the SAME blended path live uses. Returns the
        # recorded thesis, or falls back to the rule engine when no record
        # exists for this (symbol, time).
        if getattr(self, "_offline_thesis_fn", None) is not None:
            rec = self._offline_thesis_fn(signal, indicators, as_of)
            if rec is not None:
                return rec
            return self._rule_thesis(signal, indicators, "RULE_ENGINE_NO_RECORD", why)

        if self._llm is None:
            return self._rule_thesis(signal, indicators, "RULE_ENGINE", why)

        # THE RULE ENGINE DECIDES unless LLM_DECIDES is on. Beside each
        # decision the LLM is asked through the same pipeline as before (the
        # call below, as a shadow, under the same budget, tiering and sweep
        # valve), so its calibration rows keep coming; only its say changes.
        # A rule engine with no side (the neutral zone) makes no idea, so the
        # LLM is not asked there, and that spend stops.
        if not _shadow and not CONFIG.analyzer.llm_decides:
            decision = self._rule_thesis(signal, indicators, "RULE_ENGINE_DECIDES", why)
            if decision is None:
                return None
            # No `why` for the shadow: its unread reply is not why a decision
            # is or isn't made.
            shadow = await self._llm_thesis(
                signal, indicators, order_flow=order_flow, is_admin=is_admin,
                user_id=user_id, user_tier=user_tier, as_of=as_of,
                background=background, _shadow=True)
            # Only the LLM's own call is its view: a shadow the pipeline sent
            # to the rule engine (budget, tier 1, throttle) is not.
            if shadow is not None and thesis_decided_by(shadow.get("source")) == DECIDED_BY_LLM:
                decision["shadow_llm"] = {
                    k: shadow.get(k) for k in ("direction", "confidence", "reasoning",
                                               "model_used", "source", "prompt_hash")}
            return decision

        # LLM_BACKGROUND_SCANS=off: route BACKGROUND sweep analyses (no
        # user_id — engine-initiated) to the rule engine while keeping every
        # user-invoked analysis on the LLM. The valve exists because a full
        # sweep (~85 candidates, one call every 3-4s) is more volume than a
        # single serving GPU can absorb — with training sharing the card it
        # produced a timeout storm that flapped the brain OFFLINE/online and
        # doubled training time. Default ON preserves historical behavior.
        if user_id is None and os.getenv(
                "LLM_BACKGROUND_SCANS", "on").strip().lower() in ("off", "false", "0"):
            return self._rule_thesis(signal, indicators, "RULE_ENGINE_BG_THROTTLE", why)

        # ── Optimization 1: Semantic Cache ──
        # Scope the key by the answering model's routing identity (default OFF →
        # byte-identical) so an admin/premium/BYOK thesis (or a tier-1 rule
        # result) is never served to a basic user with the same buckets.
        cache_scope = ""
        if getattr(CONFIG.analyzer, "llm_cache_scoped_key", False):
            cache_scope = self._llm_cache_scope(
                signal, indicators, is_admin, user_id, user_tier)
        cache_key = SemanticLLMCache.build_cache_key(
            signal.symbol, indicators, scope=cache_scope)
        cached = self._llm_cache.get(cache_key)
        if cached is not None:
            # Stats tracked by cache internally -- no double-count
            cached_copy = dict(cached)
            cached_copy["source"] = cached_copy.get("source", "LLM") + "_CACHED"
            return cached_copy
        # Stats tracked by cache internally -- no double-count

        # ── Optimization 2: Adaptive Frequency ──
        # ── The background-sweep valve ──
        # LLM_BACKGROUND_SCANS=off sends the autonomous sweep to the rule
        # engine and leaves every user-invoked analysis on the LLM. See
        # CONFIG.analyzer.llm_background_scans for why (a sweep is 12 analyses
        # in flight against one serving GPU; the queue blows the 90s per-symbol
        # budget, the 300s phase cap cancels the rest, and the exhausted-
        # providers path flaps the brain OFFLINE).
        #
        # KEYED ON AN EXPLICIT FLAG, NOT ON `user_id is None`. That was the
        # first draft and it does not discriminate: four USER-INVOKED paths
        # reach here with no user_id — scan_skill._scan_single (the Telegram
        # /scan handler), skill_registry._run_symbol_scan, and two skill
        # execute() bodies. Keying on the absent id would have downgraded all
        # four to the rule engine while the comment above it promised it kept
        # user-invoked analyses on the LLM, and nothing in the reply would have
        # said so. `background` is set in exactly one place — the tick's
        # analyze phase — so what it means is checkable rather than inferred.
        #
        # This returns BEFORE the LLM is attempted, so it deliberately does not
        # touch _llm_degraded_streak: rule-engine-by-design is not a provider
        # failure, and counting it as one would report the brain offline
        # because we told it to stay quiet.
        if background and not CONFIG.analyzer.llm_background_scans:
            self._opt_stats.record_adaptive_skip()
            return self._rule_thesis(signal, indicators, "RULE_ENGINE_BG_THROTTLE", why)

        if not AdaptiveFrequency.should_use_llm(signal, indicators):
            self._opt_stats.record_adaptive_skip()
            return self._rule_thesis(signal, indicators, "RULE_ENGINE_ADAPTIVE", why)

        # ── Optimization 3: Tiered Pipeline ──
        tier = TieredPipeline.effective_tier(indicators, signal)
        self._opt_stats.record_tier(tier)

        if tier == 1:
            # Tier 1: Rule engine handles clear-cut signals (FREE)
            result = self._rule_thesis(signal, indicators, "RULE_ENGINE_TIER1", why)
            if result is None:
                return None
            # #42: do NOT cache the tier-1 rule result under the LLM cache key.
            # The key is built from coarse indicator buckets, so a later signal
            # that buckets to the same key but classifies tier 2/3 would hit this
            # entry and be served a cheap rule thesis as "LLM_CACHED" instead of
            # running the LLM. Rule computation is free, so recomputing on the
            # rare tier-1 collision costs nothing and keeps the cache LLM-only.
            return result

        # Budget guard: fall back to rules when daily limit exceeded (fix J)
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        if today != self._llm_day:
            self._llm_day = today
            self._llm_calls_today = 0
        if self._llm_calls_today >= CONFIG.llm.daily_call_limit:
            audit(trade_log, f"LLM daily budget exhausted ({self._llm_calls_today} calls), using rules",
                  action="analyze", result="LLM_BUDGET")
            return self._rule_thesis(signal, indicators, "RULE_ENGINE_BUDGET", why)

        # Dollar budget guard: fall back to rules when the thesis cap is
        # exceeded. With LLM_DAILY_BUDGET_THESIS_USD unset this is still the
        # combined total. With it set, chat's dollars are not the thesis's.
        #
        # `LLM_BUDGET_EXEMPT_SELF_HOSTED` (off by default): the dollars are
        # spent, and a call to this install's own model server costs none. So
        # with the switch on the decision waits until the provider is known
        # (`_usd_snap`, read below by `budget_bound_for`, the reading chat
        # uses). Off, it is made here, before the prompt is built, as before.
        def _rules_on_dollars(_snap: CostSummary) -> Optional[dict]:
            audit(trade_log,
                  f"LLM daily dollar budget exhausted (${_snap.llm_cost_usd:.4f}, "
                  f"thesis cap {CONFIG.llm.thesis_budget_usd}), using rules",
                  action="analyze", result="LLM_BUDGET_USD")
            return self._rule_thesis(signal, indicators, "RULE_ENGINE_BUDGET", why)

        _usd_snap = None
        if self._cost is not None:
            snap = self._cost.snapshot()
            if thesis_dollar_exhausted(snap, CONFIG.llm):
                if not self_hosted_exemption_on():
                    return _rules_on_dollars(snap)
                _usd_snap = snap

        prompt = self._build_prompt(signal, indicators, order_flow)

        # Hash prompt for calibration replay (cheap — ~0.01ms)
        import hashlib as _hl
        _prompt_hash = _hl.sha256(prompt.encode()).hexdigest()[:16]

        # Tier-based model routing:
        #   Tier 2 → scan model (cheap/fast — e.g. Qwen for non-admin, Sonnet for admin)
        #   Tier 3 → thesis model (strong reasoning — e.g. Sonnet for all)
        use_full_model = tier == 3
        # Multi-tier routing: select client based on admin status
        if is_admin:
            # Admin: use premium clients for all tiers
            if use_full_model and self._admin_thesis_client is not None:
                active_client = self._admin_thesis_client
                active_cfg = self._admin_thesis_config
                model = self._admin_thesis_config.model
            elif not use_full_model and self._admin_scan_client is not None:
                active_client = self._admin_scan_client
                active_cfg = self._admin_scan_config
                model = self._admin_scan_config.model
            else:
                active_client = self._llm
                active_cfg = self._resolve_llm_config()
                model = self.THESIS_MODEL if use_full_model else self.SCAN_MODEL
        else:
            # Non-admin: use cheap tier-specific clients
            if use_full_model and self._thesis_client is not None:
                active_client = self._thesis_client
                active_cfg = self._thesis_config
                model = self._thesis_config.model
            elif not use_full_model and self._scan_client is not None:
                active_client = self._scan_client
                active_cfg = self._scan_config
                model = self._scan_config.model
            else:
                active_client = self._llm
                active_cfg = self._resolve_llm_config()
                model = self.THESIS_MODEL if use_full_model else self.SCAN_MODEL
        # The operator clients are shared across loops; this loop's own.
        # (The per-user and per-tier clients below are built per call.)
        active_client = self._on_this_loop(active_client, active_cfg)

        # Per-user BYOK routing (opt-in, default OFF): for a command the user ran
        # by hand, route the thesis through THEIR own provider key. Fail-open —
        # (None, None) leaves the operator client selected above untouched.
        _user_client, _user_cfg = self._maybe_user_client(user_id)
        if _user_client is not None:
            active_client = _user_client
            active_cfg = _user_cfg
            model = _user_cfg.model
            audit(trade_log,
                  f"Per-user LLM routing: user={user_id} "
                  f"{_user_cfg.provider.value}/{model}",
                  action="per_user_llm", result="ROUTED",
                  data={"user_id": str(user_id), "provider": _user_cfg.provider.value})
        else:
            # No BYOK key → route by the user's TIER to operator-funded premium
            # models (elite/pro/admin); basic/free keep the default. Fail-open.
            _tier_client, _tier_cfg, _tier_model = self._maybe_tier_client(user_tier, use_full_model)
            if _tier_client is not None:
                active_client = _tier_client
                active_cfg = _tier_cfg
                model = _tier_model
                audit(trade_log,
                      f"Tier LLM routing: tier={user_tier} "
                      f"{_tier_cfg.provider.value}/{model}",
                      action="tier_llm", result="ROUTED",
                      data={"user_tier": str(user_tier), "provider": _tier_cfg.provider.value})

        # The day's dollars are spent and the provider is now known. A paid
        # one falls to the rules exactly as the guard above would have sent
        # it; a self-hosted one is called. A provider nobody can name is
        # held like a paid one.
        if _usd_snap is not None and budget_bound_for(
                _usd_snap, CONFIG.llm,
                active_cfg.provider if active_cfg is not None else None,
                scope=SCOPE_THESIS):
            return _rules_on_dollars(_usd_snap)

        category = "thesis" if use_full_model else "analyze"
        max_tokens = CONFIG.llm.max_tokens if use_full_model else 512
        tier_label = TieredPipeline.tier_label(tier)

        # The shared endpoint breaker (`bot/llm/endpoint_health.py`), for the
        # operator's endpoints only: a member's own key is theirs. A paused
        # primary is not called; the walk below still runs, and the card says
        # it was paused rather than that it failed again.
        _gate = (LLM_HEALTH.gate_for(active_cfg, model=model)
                 if _user_client is None and active_cfg is not None else None)

        try:
            if _gate is not None and not _gate.allowed:
                raise EndpointPaused(_gate)
            # Rate-limit before calling to prevent 429s
            await self._rate_limiter.acquire()

            sdk_type = active_cfg.sdk_type() if active_cfg else "openai"

            # System prompt must mention "json" when using json_object response_format
            # (required by Groq and some other providers). Audit fix #7: JSON
            # mode is now enforced on BOTH tiers of the OpenAI-compatible path
            # — the thesis tier previously relied on regex parsing alone. The
            # full-model prompt already specifies a JSON output contract.
            use_json_format = sdk_type != "anthropic"

            # Enhanced system prompt for Opus/Sonnet — structured for best trade analysis
            _TRADING_SYSTEM_PROMPT = (
                "You are RUNECLAW, an elite crypto trading analyst operating on Bitget Futures.\n\n"
                "## Your Role\n"
                "Decide whether the data shows a trade, in which direction, and how strongly "
                "the evidence supports it. You are risk-first: capital preservation always "
                "outweighs potential gains. The engine sets the entry, stop, target and size "
                "itself and applies its own reward:risk minimum, so do not propose levels.\n\n"
                "## Analysis Framework\n"
                "1. TREND: Identify the dominant trend on the given timeframe using price action, "
                "SMAs, and momentum indicators\n"
                "2. STRUCTURE: Find key support/resistance levels, VWAP, and Fibonacci zones\n"
                "3. CONFLUENCE: Count how many independent signals align (RSI, volume, patterns, "
                "order flow). Require 3+ for a trade idea.\n"
                "4. INVALIDATION: Name the level or reading in the data that would prove the "
                "idea wrong.\n"
                "5. CONVICTION: Score 0.0-1.0 based on confluence strength, not gut feeling.\n\n"
                "## Output Format\n"
                "Return a JSON object with exactly these keys:\n"
                "- direction: \"LONG\", \"SHORT\" or null\n"
                "- confidence: float 0.0-1.0\n"
                "- reasoning: string -- 2-3 sentences citing specific indicators and levels from "
                "the data, then \"Against: \" and the single strongest reason this trade fails.\n\n"
                "If no clear setup exists, return: {\"direction\": null, \"confidence\": 0.0, "
                "\"reasoning\": \"No trade -- missing: [the one thing the setup lacks, or the "
                "reading that points the other way]\"}\n\n"
                "## Rules\n"
                "- Never force a trade. \"No trade\" is a valid and often correct answer.\n"
                "- Use exact prices from the data provided, not rounded approximations.\n"
                "- Never invent indicator values, patterns, or levels that are not in the "
                "provided data — cite only what was given to you.\n"
                "- Keep what the data shows apart from what you infer from it.\n"
                "- Never express certainty about future price; probabilities only. No "
                "guarantees, ever.\n"
                "- If your own confidence is below 0.55, return direction null.\n"
            )

            # Full-model calls always keep the rich prompt (it already carries
            # the JSON output contract, so json_object mode is compatible);
            # the terse prompt (`TERSE_THESIS_PROMPT`) covers the cheap scan
            # tier only.
            sys_content = (
                _TRADING_SYSTEM_PROMPT if use_full_model else TERSE_THESIS_PROMPT
            )

            if sdk_type == "anthropic":
                # Use unified llm_complete for Anthropic (different API format)
                # Track usage from Anthropic response
                messages = [{"role": "user", "content": prompt}]

                # Apply prompt caching to system prompt — saves 90% on input costs
                # for repeated calls with the same system prompt
                system_content = [
                    {
                        "type": "text",
                        "text": sys_content,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]

                # Use extended thinking for Opus on thesis-tier calls
                create_kwargs = {
                    "model": model,
                    "max_tokens": max_tokens,
                    "system": system_content,
                    "messages": messages,
                }
                # Audit fix: the Anthropic path previously omitted the
                # configured temperature, so provider-default sampling applied
                # only here. (Dropped again below when adaptive thinking is on
                # — thinking requires default temperature.)
                #
                # LIVE INCIDENT 2026-07-16: the Claude 5 family DEPRECATED the
                # temperature parameter — sending one returns 400 and took the
                # whole brain down to the rule engine ("every provider has
                # failed 20 analyses"). `sampling_kwargs` is where that rule
                # lives now, so the four call sites cannot disagree about it,
                # and it is also what adds `top_p` when LLM_TOP_P is set.
                create_kwargs.update(_sampling(model))

                # Enable adaptive thinking for Opus 4.8+ (thesis tier)
                # Opus 4.8 ONLY supports adaptive thinking; manual budget_tokens
                # returns 400.  Adaptive lets the model decide how much to think.
                # (Fable/Mythos never reach here — thinking is always on for
                # them and the parameter itself is rejected.)
                if (use_full_model and "opus" in model.lower()
                        and not model_thinking_always_on(model)):
                    create_kwargs["thinking"] = {"type": "adaptive"}
                    # Extended thinking requires DEFAULT SAMPLING — the API
                    # rejects an explicit non-default temperature with it, and
                    # top_p is the same class of parameter. Dropping only the
                    # one we already knew about would have turned LLM_TOP_P
                    # into a 400 on every thesis-tier Opus call.
                    create_kwargs.pop("temperature", None)
                    create_kwargs.pop("top_p", None)

                # AI-2 structured outputs: enforce the thesis JSON contract on
                # every model that supports output_config.format (Claude 5
                # family + Opus 4.6+), BOTH tiers — the scan tier parses the
                # same three keys. Previously this was opus-thesis-only with a
                # LONG/SHORT-forced enum, so Sonnet 5 / Fable 5 (the admin and
                # ULTRA routes) ran unconstrained and Opus could never answer
                # "no trade"; THESIS_JSON_SCHEMA fixes both.
                if model_supports_structured_output(model):
                    create_kwargs["output_config"] = {
                        "format": {
                            "type": "json_schema",
                            "schema": THESIS_JSON_SCHEMA,
                        }
                    }
                # ULTRA (AI-1): Fable/Mythos reasoning depth rides in the same
                # output_config dict — resolve_tier_config carries it on the
                # admin thesis/learning routes.
                _cfg_effort = getattr(active_cfg, "effort", "") if active_cfg else ""
                if _cfg_effort and model_thinking_always_on(model):
                    create_kwargs.setdefault("output_config", {})["effort"] = _cfg_effort

                try:
                    response = await active_client.messages.create(**create_kwargs)
                except Exception as _temp_exc:
                    # Future-proof net: if a model we didn't anticipate rejects
                    # the temperature parameter, strip it and retry ONCE rather
                    # than failing every analysis until a code change ships.
                    # Same net for output_config.format (AI-2): a structured-
                    # output rejection degrades to a free-form call that the
                    # tolerant parser handles — never a dead brain.
                    _msg = str(_temp_exc).lower()
                    _rejected = [
                        _p for _p in ("temperature", "top_p")
                        if _p in create_kwargs and _p in _msg
                        and ("deprecated" in _msg or "unsupported" in _msg
                             or "invalid_request" in _msg)
                    ]
                    if _rejected:
                        audit(trade_log,
                              f"Anthropic rejected {'/'.join(_rejected)} for "
                              f"{model} — retrying without it",
                              action="llm_temperature_retry", result="RETRY")
                        for _p in _rejected:
                            create_kwargs.pop(_p, None)
                        response = await active_client.messages.create(**create_kwargs)
                    elif ("format" in create_kwargs.get("output_config", {})
                            and ("output_config" in _msg or "json_schema" in _msg
                                 or "structured" in _msg)):
                        audit(trade_log,
                              f"Anthropic rejected structured output for {model} — "
                              f"retrying without the schema",
                              action="llm_schema_retry", result="RETRY")
                        create_kwargs["output_config"].pop("format", None)
                        if not create_kwargs["output_config"]:
                            create_kwargs.pop("output_config")
                        response = await active_client.messages.create(**create_kwargs)
                    else:
                        raise
                # The endpoint answered. A refusal below is the model's
                # answer, not the endpoint failing.
                if _gate is not None:
                    _gate.answered()
                # Fable/Mythos-class models can decline with stop_reason=
                # "refusal" — no usable content. Raise into the except path so
                # the provider fallback chain / rule engine answers instead of
                # recording an empty response as a PARSE_FAIL.
                if getattr(response, "stop_reason", "") == "refusal":
                    raise RuntimeError(
                        "LLM declined to answer (stop_reason=refusal)")
                # Handle extended thinking response — extract text block (skip thinking blocks)
                raw_text = ""
                if response.content:
                    for block in response.content:
                        if getattr(block, "type", "") == "text":
                            raw_text = block.text
                            break
                    if not raw_text:
                        raw_text = response.content[0].text if hasattr(response.content[0], "text") else ""
                self._llm_calls_today += 1
                self._book_anthropic_usage(response, model, signal.symbol, category)
                result = self._parse_llm_response(raw_text or "")
            else:
                # OpenAI-compatible path (OpenAI, Groq, Gemini, DeepSeek, etc.)
                resp = await asyncio.wait_for(
                    active_client.chat.completions.create(
                        model=model,
                        messages=[
                            {"role": "system", "content": sys_content},
                            {"role": "user", "content": prompt},
                        ],
                        max_tokens=max_tokens,
                        response_format={"type": "json_object"} if use_json_format else None,
                        **_sampling(model),
                    ),
                    timeout=CONFIG.llm.timeout_seconds,
                )
                if _gate is not None:
                    _gate.answered()
                self._llm_calls_today += 1
                # Record actual token usage for cost accounting
                usage = getattr(resp, "usage", None)
                if usage is not None and self._cost is not None:
                    self._cost.record_llm(
                        model=model,
                        prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                        completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                        symbol=signal.symbol,
                        category=category,
                    )
                raw_text = resp.choices[0].message.content or ""
                result = self._parse_llm_response(raw_text)
            if not result.pop("_parsed", False):
                # `parse_fail` names the FIELD that could not be read. "Could
                # not be parsed" over a reply whose direction and reasoning
                # were fine sends an operator to look at the wrong thing --
                # `_leverage_field_phrase`'s lesson one subsystem over.
                audit(trade_log, "LLM response could not be parsed, blocking trade",
                      action="analyze", result="LLM_PARSE_FAIL",
                      data={"raw_text": raw_text[:200],
                            "parse_fail": result.get("_parse_fail", "")})
                if why is not None:
                    # The field the parser could not read. With no
                    # `_parse_fail`, the confidence was read and no LONG or
                    # SHORT was.
                    why.update(kind="unread",
                               field=result.get("_parse_fail") or "direction")
                return None  # C-07 FIX: do not default to LONG on parse failure
            result["source"] = f"LLM_{tier_label}"
            result["model_used"] = model
            result["prompt_hash"] = _prompt_hash
            self._ground_thesis(result, prompt, model, is_admin)

            # ── Cache the LLM response ──
            self._llm_cache.put(cache_key, result, signal.symbol)

            self._note_llm_ok()
            # Shadow A/B (opt-in): fire the same prompt at the challenger
            # model in the background. Records only — the shadow answer is
            # never read by the trading path, and errors are swallowed.
            if as_of is None:
                try:
                    from bot.llm.shadow_eval import SHADOW
                    SHADOW.maybe_spawn(self, prompt, _prompt_hash,
                                       signal.symbol, result)
                except Exception as _sp_exc:
                    note_signal_path_error("analyzer.llm_shadow_eval", _sp_exc)
            return result
        except Exception as exc:
            # A paused primary made no call: nothing to judge, nothing new to
            # log (the breaker logged the pause once), no key to condemn.
            _paused = isinstance(exc, EndpointPaused)
            if not _paused:
                if _gate is not None:
                    _gate.failed(exc)
                audit(trade_log, f"LLM error on primary provider, trying fallback: {exc}",
                      action="analyze", result="LLM_FAIL")
            # ── Cascading fallback: try alternate providers before rules ──
            # Pass the actual provider that failed (may differ from global primary
            # when tier routing is active, e.g. SCAN tier → Gemini, not Anthropic)
            failed_provider = None
            if active_cfg and hasattr(active_cfg, 'provider'):
                failed_provider = (
                    active_cfg.provider.value
                    if isinstance(active_cfg.provider, LLMProvider)
                    else str(active_cfg.provider)
                )
            fallback_result = await self._try_llm_fallback(
                prompt, signal, use_full_model, failed_provider=failed_provider,
                is_admin=is_admin, budget_snap=_usd_snap)
            if fallback_result is not None:
                fallback_result["source"] = f"LLM_FALLBACK_{fallback_result.get('_fallback_provider', 'UNKNOWN')}"
                fallback_result.pop("_fallback_provider", None)
                self._ground_thesis(fallback_result, prompt,
                                    str(fallback_result.get("model_used") or ""),
                                    is_admin)
                self._llm_cache.put(cache_key, fallback_result, signal.symbol)
                self._note_llm_ok()   # a fallback provider answered — brain is up
                return fallback_result
            # Every provider failed and we're running on the rule engine — the
            # live "quota exhausted → brain offline" signature. Record it so the
            # proactive monitor can alert once the streak crosses the threshold.
            # A paused primary's reason is the error that paused it, so the
            # card still reads why (a fixed "paused" sentence would read as
            # nothing known).
            self._note_llm_degraded(
                exc.last_error if isinstance(exc, EndpointPaused) else str(exc),
                primary=failed_provider, primary_paused=_paused)
            # Auth failures condemn the KEY, not the provider: mark this
            # config's key invalid in the key-health registry so the next
            # tier resolution auto-heals onto the next candidate key instead
            # of failing forever (recurring live incident 2026-07-11). Only
            # on a call that was made and rejected: a pause is not a fresh
            # rejection, and the operator may have checked the key since.
            try:
                from bot.llm import key_health as _kh
                if (not _paused
                        and _kh.looks_like_auth_error(str(exc))
                        and active_cfg is not None
                        and getattr(active_cfg, "api_key", "")):
                    _kh.mark_invalid(active_cfg.api_key, str(exc),
                                     source="runtime-call")
            except Exception as _sp_exc:
                note_signal_path_error("analyzer.llm_key_health", _sp_exc)
            return self._rule_thesis(signal, indicators, "RULE_ENGINE_FALLBACK", why)
        finally:
            # A cancelled analysis: no verdict on the endpoint.
            if _gate is not None:
                _gate.release()

    def _rule_thesis(self, signal: MarketSignal, indicators: dict, source: str,
                     why: Optional[dict]) -> Optional[dict]:
        """The rule engine's thesis stamped ``source``; when it has none, say
        in ``why`` that the rules found no bias and what sent the call there."""
        result = self._rule_based_thesis(signal, indicators)
        if result is None:
            if why is not None:
                why.update(kind="neutral", source=source)
            return None
        result["source"] = source
        return result

    @staticmethod
    def _ground_thesis(result: dict, prompt: str, model: str,
                       is_admin: bool) -> None:
        """Check the thesis's figures against the values it was given.

        "Never invent indicator values" was only a line in the system prompt,
        and the reasoning went onto every card as written. This asks the
        chat's own shadow rule (`grounding.shadow_check`) with the prompt as
        the support, each bare value in it standing as a dollar figure too
        (`prompt_values`), under the model's thesis ledger key. Until that
        key's rate is below the line it records and changes nothing; after,
        the unverified figures are named FIRST, because the cards split the
        reasoning at its last "Against:" and a note appended at the end would
        be read as part of the counter-case. Never raises.
        """
        try:
            from bot.nlp.grounding import (
                prompt_values,
                rate,
                shadow_check,
                thesis_ledger_key,
                unverified_note,
            )
            reasoning = result.get("reasoning")
            if not isinstance(reasoning, str) or not reasoning.strip():
                return
            key = thesis_ledger_key(model)
            sc = shadow_check(reasoning, [prompt, prompt_values(prompt)],
                              key, bool(is_admin))
            if sc.checked and key:
                audit(trade_log,
                      f"Thesis grounding {model}: "
                      f"{len(sc.unverified)} of {sc.checked} unverified",
                      action="thesis_grounding", result="SHADOW",
                      data={"model": model, "checked": sc.checked,
                            "unverified": len(sc.unverified),
                            "rate": rate(key)})
            if sc.annotate:
                result["reasoning"] = f"({unverified_note(sc.unverified)}) {reasoning}"
        except Exception as exc:  # never let a display check break a thesis
            logger.debug("thesis grounding skipped: %s", exc)

    # ── LLM health tracking (proactive degrade alert) ────────────────
    def _note_llm_ok(self) -> None:
        """A live LLM (primary or fallback provider) answered. Clears the
        degrade streak so the monitor sees the brain as healthy again."""
        self._llm_degraded_streak = 0
        self._llm_degraded_since_monotonic = 0.0
        self._llm_last_error = ""
        # The walk was evidence for a streak that is over. Keeping it would let
        # a later reader describe today's silence with yesterday's chain.
        self._llm_degraded_walk = None
        self._llm_last_ok_monotonic = time.monotonic()

    def _note_llm_degraded(self, reason: str = "", *,
                           primary: Optional[str] = None,
                           primary_paused: bool = False) -> None:
        """Every provider failed for one thesis and we fell to the rule engine.
        Advance the consecutive-fail streak; stamp when it began. ``reason`` is
        the primary provider's error — surfaced in /llmstatus and the degraded
        alert so the operator sees WHY (401 bad key / 404 model / 429 quota),
        not just that it failed (live incident: key swapped by the .env
        precedence flip, and nothing showed the auth error)."""
        if self._llm_degraded_streak == 0:
            self._llm_degraded_since_monotonic = time.monotonic()
        self._llm_degraded_streak += 1
        if reason:
            self._llm_last_error = str(reason)[:200]
        self._llm_degraded_walk = self._chain_walk_for(
            primary, reason, paused=primary_paused)

    def _chain_walk_for(self, primary: Optional[str],
                        primary_error: str,
                        paused: bool = False) -> Optional[list[dict]]:
        """The chain walk that produced this degrade, with the PRIMARY's own
        failure written into it.

        `_try_llm_fallback` records the primary as `SKIPPED_PRIMARY` with no
        error, because from inside the loop the primary is simply the step it
        must not repeat — the exception lives one frame up. And under tier
        routing the primary may not be in the analysis chain AT ALL (SCAN tier
        can point at a provider the chain does not list), in which case the
        walk has no row for the provider whose failure started everything.

        Both cases are filled in here, which is the only place that holds the
        walk and the exception at once. Never raises: this is instrumentation
        inside a fallback path, and it may not turn one failure into two.
        """
        try:
            walk = getattr(self, "_llm_last_chain_walk", None)
            if not isinstance(walk, list):
                return None
            out = [dict(step) for step in walk if isinstance(step, dict)]
            err = str(primary_error or "")[:200]
            # A paused primary was not asked this time: it is written as
            # paused, with the error that paused it, never as a fresh failure.
            outcome = _fc.PAUSED if paused else _fc.SKIPPED_PRIMARY
            if primary:
                for step in out:
                    if step.get("provider") == primary:
                        step["outcome"] = outcome
                        step["error"] = err
                        break
                else:
                    out.insert(0, {"provider": primary,
                                   "outcome": outcome,
                                   "error": err})
            return out
        except Exception:
            return None

    def note_llm_chat_failed(self, reason: str = "") -> None:
        """A CHAT call fell through every provider.

        Live, 2026-09-02: a user asked twice, got "I'm having trouble thinking
        right now" twice, then ran /llmstatus and was told "Brain: untested —
        no LLM analysis attempted since restart". Both statements were true.
        Together they said nothing had been tried, moments after two failures.

        The reason is that `_llm_degraded_streak` is fed by the analysis sweep
        and by nothing else. The chat path wrote `chat_error / ALL_FAILED` to
        the audit log and stopped there, so the surface a person actually uses
        could fail all day without moving the health signal a person checks.

        NOT FOLDED INTO THE STREAK, and the asymmetry is the point. A failure
        anywhere is evidence the brain is not answering, but the streak's
        documented meaning is "consecutive THESES where every provider failed",
        and it drives the degraded alert and the rule-engine fallback story.
        Advancing it from chat would change what that number means and what
        the alert claims. Reported alongside instead — the same treatment
        `llm_health` already gives the sweep-valve fact below, for the same
        reason: two different questions, two answers.

        Chat successes deliberately do NOT clear it. A CHAT-tier success is
        not evidence that SCAN answers; the tiers can point at different
        models, and this repo's own tier card exists because they often do.
        The count ages out of relevance via `chat_seconds_ago`, which the
        reader can weigh, rather than being silently zeroed by an unrelated
        success.

        Never raises: this runs inside the chat path's failure handler, and
        instrumentation may not turn one failure into two.
        """
        try:
            # getattr rather than direct access: analyzers built without
            # __init__ exist (several suites do it), and instrumentation that
            # silently stops recording on those is worse than one that never
            # ran — it looks like "no failures".
            self._llm_chat_failures = int(
                getattr(self, "_llm_chat_failures", 0) or 0) + 1
            self._llm_chat_last_monotonic = time.monotonic()
            if reason:
                self._llm_chat_last_error = str(reason)[:200]
        except Exception:
            pass

    def llm_health(self) -> dict:
        """Snapshot of LLM brain health for the proactive monitor / /status.

        degraded_streak: consecutive theses where every provider failed and the
        rule engine answered instead (0 = healthy or LLM-by-design-off).
        degraded_seconds: how long the current all-fail streak has persisted.
        """
        now = time.monotonic()
        since = self._llm_degraded_since_monotonic
        return {
            "degraded_streak": self._llm_degraded_streak,
            # Per-provider outcomes behind THIS streak, or None when no walk
            # was recorded. `None` and `[]` are different readings and the
            # card treats them differently: absent means "which providers
            # were tried was not recorded", empty means the chain had no
            # step to take. See bot/llm/failure_cause.attempt_summary.
            # getattr, not direct access: analyzers built without __init__
            # exist (several suites do it), and the sibling `chat_failures`
            # field below already reaches for this reason. A snapshot that
            # RAISED here would take the whole degraded card down.
            "chain_walk": getattr(self, "_llm_degraded_walk", None),
            "degraded_seconds": (now - since) if since > 0 else 0.0,
            "last_ok_seconds_ago": (
                (now - self._llm_last_ok_monotonic)
                if self._llm_last_ok_monotonic > 0 else None),
            "last_error": self._llm_last_error,
            # Chat calls that fell through every provider. A THIRD claim, and
            # the one that was missing when a user watched chat fail twice and
            # then read "untested". See note_llm_chat_failed for why it is not
            # folded into the streak.
            "chat_failures": int(getattr(self, "_llm_chat_failures", 0) or 0),
            "chat_last_error": getattr(self, "_llm_chat_last_error", "") or "",
            "chat_seconds_ago": (
                (now - _chat_at) if (_chat_at := float(
                    getattr(self, "_llm_chat_last_monotonic", 0.0) or 0.0)) > 0
                else None),
            # A DIFFERENT CLAIM from the four above, deliberately reported
            # alongside them rather than folded in. The streak answers "is the
            # brain answering"; this answers "is the autonomous sweep ASKING".
            # With the valve off the sweep never calls the LLM, so a user
            # analysis can keep the streak at 0 and last_ok fresh — perfectly
            # HEALTHY — while every background signal is rule-only. Nothing in
            # the four fields above can say that, and proactive_monitor's
            # "RUNNING ON RULES" alert cannot fire for it by design (the valve
            # returns before any provider is attempted, so it never touches the
            # streak). Reported here so a surface can say it out loud instead
            # of the state being true and invisible.
            "background_scans_llm": bool(
                getattr(CONFIG.analyzer, "llm_background_scans", True)),
        }

    def _book_anthropic_usage(self, response, model: str, symbol: str,
                              category: str) -> None:
        """Book one Anthropic thesis response's measured usage.

        The system prompt is cached (``cache_control`` in `_llm_thesis`), so
        a response reports the cache's reads and writes BESIDE
        ``input_tokens`` and they bill at their own rates
        (`bot.core.cost.llm_call_cost`). Booking ``input_tokens`` alone left
        every cache write (1.25x the input price) out of the guard's total.
        """
        _usage = getattr(response, "usage", None)
        if _usage is None or self._cost is None:
            return
        _cache_read, _cache_write = cache_pair(response)
        self._cost.record_llm(
            model=model,
            prompt_tokens=getattr(_usage, "input_tokens", 0) or 0,
            completion_tokens=getattr(_usage, "output_tokens", 0) or 0,
            symbol=symbol,
            category=category,
            cache_read_tokens=_cache_read,
            cache_write_tokens=_cache_write,
        )

    async def _try_llm_fallback(
        self,
        prompt: str,
        signal: MarketSignal,
        use_full_model: bool,
        failed_provider: Optional[str] = None,
        is_admin: bool = False,
        budget_snap=None,
    ) -> Optional[dict]:
        """Try alternate LLM providers when the primary fails (rate limit, error).

        ``budget_snap`` is the cost snapshot of a day whose dollar budget was
        already spent when this analysis began. It is handed in only when the
        primary was let through as a self-hosted model
        (`LLM_BUDGET_EXEMPT_SELF_HOSTED`); each step here is then asked
        whether the budget holds it, and a paid step is not contacted. None,
        the default and the only value with the switch off, asks nothing.

        Cascading order is ``FALLBACK_CHAINS["analysis"]`` in
        bot/llm/provider.py, beside the catalogue whose retirements it must
        follow: Alibaba Qwen, Gemini, Groq, Anthropic — admin callers only;
        the operator's Claude key is reserved for admin use, matching
        resolve_tier_config()'s hard non-admin guard for the primary path —
        then DeepSeek.

        Skips the provider that actually failed (which may differ from the global
        primary when tier routing is active — e.g. SCAN tier uses Gemini while
        global primary is Anthropic).
        Returns parsed result dict or None if all fallbacks fail.
        """
        import os as _os

        # Use the explicitly-passed failed provider if available,
        # otherwise fall back to global primary (backward compat)
        skip_provider = failed_provider
        if not skip_provider and self._llm_config:
            skip_provider = (
                self._llm_config.provider.value
                if isinstance(self._llm_config.provider, LLMProvider)
                else str(self._llm_config.provider)
            )

        # The chain lives beside the model catalogue in bot/llm/provider.py
        # (`FALLBACK_CHAINS`), where a retired id is fixed once: the literal
        # list that used to sit here named a Groq model the catalogue had
        # already recorded as retired. `is_admin` decides whether the
        # operator's reserved Anthropic key is in it. Skip the provider that
        # actually failed.
        # WHAT THE WALK ACTUALLY DID, recorded per provider. Three of the
        # `continue`s below mean the provider was never contacted, and until
        # this list existed nothing downstream could tell them from a provider
        # that was asked and raised — so `_check_llm_degraded` printed "Every
        # LLM provider has failed" for a chain in which one was tried and three
        # were skipped for want of a key. See bot/llm/failure_cause.py.
        walk: list[dict] = []
        for provider, key_env, default_model in fallback_chain("analysis", is_admin=is_admin):
            if provider.value == skip_provider:
                # Not a fresh attempt and not a provider that went unasked: it
                # is the one that just failed on the primary path, which is the
                # failure this whole alert is about.
                walk.append({"provider": provider.value,
                             "outcome": _fc.SKIPPED_PRIMARY, "error": ""})
                continue  # Skip the one that just failed

            api_key = _os.getenv(key_env, "")
            if not api_key:
                walk.append({"provider": provider.value,
                             "outcome": _fc.NO_KEY, "error": ""})
                continue  # No key configured for this provider

            if budget_snap is not None:
                _fb_bound = budget_bound_for(budget_snap, CONFIG.llm, provider,
                                             scope=SCOPE_THESIS)
                if _fb_bound:
                    # Keyed and working, and not asked: the day has no
                    # dollars left for it. Its own outcome, so the card does
                    # not report a missing key or a failure.
                    walk.append({"provider": provider.value,
                                 "outcome": _fc.OVER_BUDGET, "error": _fb_bound})
                    continue

            _fb_gate = None
            try:
                catalog = PROVIDER_CATALOG.get(provider, {})
                fb_config = LLMConfig(
                    provider=provider,
                    api_key=api_key,
                    model=default_model,
                    base_url=catalog.get("base_url", ""),
                )
                # Failed recently and paused (`bot/llm/endpoint_health.py`):
                # not contacted, its client not even built. The row keeps the
                # error that paused it, so the card still reads why.
                _fb_gate = LLM_HEALTH.gate_for(fb_config)
                if not _fb_gate.allowed:
                    walk.append({"provider": provider.value,
                                 "outcome": _fc.PAUSED,
                                 "error": _fb_gate.last_error})
                    continue
                fb_client = create_llm_client(fb_config)
                if fb_client is None:
                    walk.append({"provider": provider.value,
                                 "outcome": _fc.NO_CLIENT, "error": ""})
                    continue

                sdk_type = fb_config.sdk_type()
                sys_content = TERSE_THESIS_PROMPT

                if sdk_type == "anthropic":
                    # AI-2: enforce the thesis contract on the fallback too
                    # (claude-sonnet-5 supports output_config.format; the
                    # schema is silently skipped for models that don't).
                    _fb_usage: dict = {}
                    raw_text = await llm_complete(fb_client, fb_config, sys_content, prompt,
                                                  json_schema=THESIS_JSON_SCHEMA,
                                                  usage_out=_fb_usage)
                    # The measured usage, cached system prompt included; an
                    # estimate from char length only where the response
                    # reported none, so the guard still sees the spend.
                    _pt = (_fb_usage["in"] if "in" in _fb_usage
                           else self._estimate_tokens(sys_content + prompt))
                    _ct = (_fb_usage["out"] if "out" in _fb_usage
                           else self._estimate_tokens(raw_text or ""))
                    _fb_cache = cache_kwargs(_fb_usage)
                else:
                    resp = await asyncio.wait_for(
                        fb_client.chat.completions.create(
                            model=default_model,
                            messages=[
                                {"role": "system", "content": sys_content},
                                {"role": "user", "content": prompt},
                            ],
                            max_tokens=CONFIG.llm.max_tokens if use_full_model else 512,
                            # AI-2: same json_object mode the primary
                            # OpenAI-compatible path has enforced since audit
                            # fix #7 — sys_content mentions "json" as required.
                            response_format={"type": "json_object"},
                            **_sampling(default_model),
                        ),
                        timeout=CONFIG.llm.timeout_seconds + 5,  # extra grace for fallback
                    )
                    raw_text = resp.choices[0].message.content or ""
                    _u = getattr(resp, "usage", None)
                    _pt = (getattr(_u, "prompt_tokens", 0) or 0) if _u is not None \
                        else self._estimate_tokens(sys_content + prompt)
                    _ct = (getattr(_u, "completion_tokens", 0) or 0) if _u is not None \
                        else self._estimate_tokens(raw_text or "")
                    # An OpenAI-compatible count holds its cached tokens.
                    _fb_cache = cache_kwargs({})
                # It answered. Whether the answer parses is a separate fact,
                # recorded below; the host is up either way.
                _fb_gate.answered()

                # Account this billable fallback call against the daily budgets
                # (deep-audit medium). Done here — after a successful API response,
                # before the parse check — so every billable round-trip counts,
                # mirroring the primary path. Gated default-OFF → byte-identical.
                if getattr(CONFIG.llm, "fallback_cost_accounting_enabled", False):
                    self._llm_calls_today += 1
                    if self._cost is not None:
                        self._cost.record_llm(
                            model=default_model,
                            prompt_tokens=_pt,
                            completion_tokens=_ct,
                            symbol=signal.symbol,
                            category="thesis" if use_full_model else "analyze",
                            **_fb_cache,
                        )

                result = self._parse_llm_response(raw_text or "")
                # C-07 FIX (fallback path): block trade on parse failure,
                # same as the primary provider path.  Without this check,
                # direction=None slips through and implicitly becomes SHORT.
                if not result.pop("_parsed", False):
                    audit(trade_log,
                          f"LLM fallback {provider.value} returned unparseable response, blocking trade",
                          action="llm_fallback", result="LLM_PARSE_FAIL",
                          data={"provider": provider.value, "model": default_model,
                                "raw_text": (raw_text or "")[:200],
                                "parse_fail": result.get("_parse_fail", "")})
                    # ANSWERED, and the reply was unusable. Not the same event
                    # as a provider that could not be reached, and the card
                    # must not report a working host as a dead one.
                    walk.append({"provider": provider.value,
                                 "outcome": _fc.UNPARSEABLE,
                                 "error": "reply did not parse"})
                    continue  # try next fallback provider
                result["_fallback_provider"] = provider.value.upper()
                result["model_used"] = default_model
                audit(scan_log,
                      f"LLM fallback succeeded via {provider.value}: {signal.symbol}",
                      action="llm_fallback", result="OK",
                      data={"provider": provider.value, "model": default_model})
                # A success ends the walk, and the walk is only ever read by
                # the degraded card — which does not fire on a success. Stash
                # it anyway so a later reader cannot find a stale one.
                self._llm_last_chain_walk = walk
                return result

            except Exception as fb_exc:
                if _fb_gate is not None:
                    _fb_gate.failed(fb_exc)
                audit(trade_log,
                      f"LLM fallback {provider.value} also failed: {fb_exc}",
                      action="llm_fallback", result="FAIL",
                      data={"provider": provider.value})
                # The audit log was the ONLY place this error went, which is
                # why the card's "Last error" was the primary's — the first
                # one, under a label that says last.
                walk.append({"provider": provider.value,
                             "outcome": _fc.FAILED, "error": str(fb_exc)[:200]})
                continue
            finally:
                # No client, a cancelled walk: no verdict on the endpoint.
                if _fb_gate is not None:
                    _fb_gate.release()

        # All fallbacks exhausted
        audit(trade_log, "All LLM fallback providers exhausted, using rule engine",
              action="llm_fallback", result="ALL_EXHAUSTED")
        self._llm_last_chain_walk = walk
        return None

    @property
    def optimization_stats(self) -> dict:
        """Combined optimization stats: cache + tiers + adaptive + batching."""
        cache_snap = self._llm_cache.snapshot()
        opt_snap = self._opt_stats.snapshot()
        opt_snap["cache"] = cache_snap
        # Merge cost savings
        total_saved = (
            opt_snap["savings"]["estimated_cost_saved_usd"]
            + cache_snap["estimated_cost_saved_usd"]
        )
        opt_snap["savings"]["total_estimated_cost_saved_usd"] = round(total_saved, 4)
        total_tokens = (
            opt_snap["savings"]["estimated_tokens_saved"]
            + cache_snap["estimated_tokens_saved"]
        )
        opt_snap["savings"]["total_estimated_tokens_saved"] = total_tokens
        return opt_snap

    # -- E8: VWAP Resilience Ranker --

    @staticmethod
    def rank_vwap_resilience(results: list[dict], direction: str = "long") -> list[dict]:
        """E8: Rank symbols by VWAP resilience score.

        resilience_score = (price - VWAP) / VWAP * 100

        For LONG candidates: sort descending (closest to/above VWAP = first to flip)
        For SHORT candidates: sort ascending (most below VWAP = most damaged)

        Args:
            results: list of dicts with at least {symbol, price, vwap}
            direction: "long" or "short"

        Returns:
            Ranked list of dicts with: symbol, price, vwap, vwap_gap_pct, rank
        """
        ranked = []
        for r in results:
            price = r.get("price", 0)
            vwap = r.get("vwap", 0)
            symbol = r.get("symbol", "???")
            if not vwap or vwap <= 0 or not price or price <= 0:
                continue
            gap_pct = (price - vwap) / vwap * 100
            ranked.append({
                "symbol": symbol,
                "price": record_level(price),
                "vwap": record_level(vwap),
                "vwap_gap_pct": round(gap_pct, 2),
                "book_bias": r.get("book_imbalance", 0),
                "rsi": r.get("rsi", None),
            })

        reverse = direction.lower() == "long"  # descending for longs, ascending for shorts
        ranked.sort(key=lambda x: x["vwap_gap_pct"], reverse=reverse)

        for i, item in enumerate(ranked):
            item["rank"] = i + 1

        return ranked

    @staticmethod
    def _build_prompt(signal: MarketSignal, indicators: dict, order_flow=None) -> str:
        """Build a compressed prompt for LLM analysis.

        Token optimization:
          - Single-line KV format instead of verbose prose
          - Strip redundant whitespace
          - Hard cap at 4000 chars (~1000 tokens) to prevent prompt bloat
          - Order flow appended only when available

        AG-H1: Symbol is validated before interpolation into the prompt.
        """
        # Sanitize symbol to prevent prompt injection via symbol strings
        safe_symbol = _sanitize_symbol(signal.symbol)

        parts = [
            f"Analyze {safe_symbol}.",
            f"Price=${signal.price} 24h={signal.change_pct_24h}% vol_spike={signal.volume_spike}",
            f"Regime={indicators.get('regime', 'UNKNOWN')} Confluence={indicators.get('confluence', 0):.2f}",
            f"RSI={indicators.get('rsi')} MACD={indicators.get('macd')} MACD_hist={indicators.get('macd_histogram')}",
            f"ADX={indicators.get('adx')} +DI={indicators.get('plus_di')} -DI={indicators.get('minus_di')}",
            f"BB_upper={indicators.get('bb_upper')} BB_lower={indicators.get('bb_lower')} BB_%B={indicators.get('bb_pct_b')}",
            f"VWAP={indicators.get('vwap', 'N/A')} OBV={indicators.get('obv_trend', 'N/A')}",
            f"Fib: zone={indicators.get('fib_zone', 'N/A')} 618={indicators.get('fib_618', 'N/A')} 382={indicators.get('fib_382', 'N/A')}",
        ]

        # Ground the thesis in the actual confluence electorate: the top
        # signed votes (name, vote, weight) that drove the score. The model
        # is told to cite these rather than invent its own indicator reads.
        _tv = indicators.get("_top_votes") or []
        if _tv:
            parts.append("TopVotes: " + " | ".join(
                f"{n} {v:+.2f}x{w:.2f}" for n, v, w in _tv))
            parts.append("Cite TopVotes names when reasoning; do not contradict their signs without saying why.")

        candle_patterns = indicators.get("candle_patterns", {})
        if candle_patterns:
            candle_str = ", ".join(f"{k}({v[:4]})" for k, v in candle_patterns.items())
            parts.append(f"Candles: {candle_str}")

        # Additional indicators for LLM context
        if "poc_price" in indicators and indicators["poc_price"] > 0:
            # Four decimals printed a sub-cent POC as $0.0000 in the model's
            # evidence; below a cent the level keeps its significant digits.
            _poc = indicators["poc_price"]
            parts.append(f"POC=${_poc:.4f}" if _poc >= 0.01
                         else f"POC=${record_level(_poc)}")
            parts.append(f"price_vs_poc={indicators.get('price_vs_poc', 'unknown')}")
        if indicators.get("kc_squeeze"):
            parts.append("squeeze=ACTIVE")
        if "ema_9" in indicators and "ema_21" in indicators:
            ema_trend = "bullish" if indicators["ema_9"] > indicators["ema_21"] else "bearish"
            parts.append(f"ema_ribbon={ema_trend}")
        if "taker_buy_ratio" in indicators:
            parts.append(f"taker_ratio={indicators['taker_buy_ratio']:.2f}")

        if order_flow is not None:
            funding = f"{order_flow.funding_rate:.6f}" if order_flow.funding_rate is not None else "N/A"
            parts.append(
                f"OrderFlow: imbalance={order_flow.book_imbalance:.2f} cvd={order_flow.cvd_trend} "
                f"div={order_flow.cvd_price_divergence} whale={order_flow.whale_bias} "
                f"funding={funding} smart={order_flow.smart_money_score:.2f}"
            )

        # Add regime-aware instruction to guide the LLM toward trend-aligned trades
        regime_str = indicators.get('regime', 'UNKNOWN')
        regime_hint = ""
        if regime_str == "TREND_UP":
            regime_hint = "IMPORTANT: Regime is TREND_UP — strongly prefer LONG setups. Only suggest SHORT if overwhelming bearish evidence exists."
        elif regime_str == "TREND_DOWN":
            regime_hint = "IMPORTANT: Regime is TREND_DOWN — strongly prefer SHORT setups. Only suggest LONG if overwhelming bullish evidence exists."
        elif regime_str in ("RANGE", "CHOP"):
            regime_hint = "Regime is RANGE/CHOP — look for mean-reversion setups at extremes. Avoid trend-following."

        if regime_hint:
            parts.append(regime_hint)

        parts.append(
            'Respond in json: {"direction": "LONG, SHORT or null", "confidence": 0.0-1.0, '
            '"reasoning": "one paragraph, ending with Against: and the strongest reason it fails"}'
        )

        prompt = "\n".join(parts)
        # Hard cap to prevent unbounded token usage
        return prompt[:4000]

    @staticmethod
    def _parse_llm_response(text: str) -> dict:
        """Parse LLM response with robust extraction.
        Handles both plain-text (DIRECTION: X) and JSON mode responses.
        Returns a dict with direction, confidence, reasoning, and _parsed flag.
        _parsed=False means we fell back to defaults (LLM output was malformed).
        """
        import json as _json
        result: dict = {"direction": None, "confidence": 0.0, "reasoning": "", "_parsed": False}

        # Try JSON mode first (structured output from gpt-4o-mini)
        stripped = text.strip()
        # Strip markdown code fences (common with Gemini models)
        if stripped.startswith("```"):
            # Remove opening fence (```json or ```)
            first_newline = stripped.find("\n")
            if first_newline > 0:
                stripped = stripped[first_newline + 1:]
            # Remove closing fence
            if stripped.rstrip().endswith("```"):
                stripped = stripped.rstrip()[:-3].rstrip()
        if stripped.startswith("{"):
            try:
                data = _json.loads(stripped)
                d = str(data.get("direction", data.get("DIRECTION", ""))).upper()
                if "SHORT" in d:
                    result["direction"] = "SHORT"
                elif "LONG" in d:
                    result["direction"] = "LONG"
                # The default is None, never 0.0: an ABSENT confidence is not
                # a measured no-conviction, and the prompt's own no-trade
                # contract spends a REAL 0.0 to say that. `_parsed=True` over
                # a fabricated figure is what made the guard below pass on it.
                conf = confidence_on_record(
                    data.get("confidence", data.get("CONFIDENCE")))
                if conf is None:
                    # Malformed output in the sense `_parsed` already means:
                    # `max(0.0, min(1.0, float(conf)))` answered 1.0 for 2.5,
                    # for a percent-as-integer, for JSON `true`, and for a bare
                    # NaN/Infinity token -- the MAXIMUM confidence, from a
                    # value nobody could read -- and 0.0 for a negative one.
                    result["_parse_fail"] = "confidence"
                    return result
                result["confidence"] = conf
                # `str()` turned a JSON `null` into the four-character string
                # "None", which is TRUTHY -- so it displaced the honest
                # fallback sentence one caller up and was rendered to a person
                # as the reason the bot declined to trade. A reasoning that is
                # not a string is an absence, and "" is what an absence looks
                # like to every reader of this field.
                _reason = data.get("reasoning", data.get("REASONING", ""))
                result["reasoning"] = _reason if isinstance(_reason, str) else ""
                result["_parsed"] = True
                return result
            except (ValueError, TypeError, _json.JSONDecodeError):
                pass  # fall through to line-by-line parsing

        # Line-by-line parsing for plain-text responses. This is the branch the
        # ANTHROPIC path lands in -- `use_json_format` is `sdk_type !=
        # "anthropic"` -- so it is not the exotic half, and its regex takes a
        # bare integer: `CONFIDENCE: 85`, `8/10` and `7 out of 10` are ordinary
        # phrasings that the old clamp turned into the MAXIMUM confidence.
        conf_read = False
        for line in stripped.splitlines():
            line_clean = line.strip()
            upper = line_clean.upper()
            if upper.startswith("DIRECTION"):
                rest = line_clean.split(":", 1)[-1] if ":" in line_clean else line_clean.split("-", 1)[-1]
                if "SHORT" in rest.upper():
                    result["direction"] = "SHORT"
                elif "LONG" in rest.upper():
                    result["direction"] = "LONG"
            elif upper.startswith("CONFIDENCE"):
                rest = line_clean.split(":", 1)[-1] if ":" in line_clean else line_clean.split("-", 1)[-1]
                # The reading is asked about the WHOLE remainder, not the first
                # digit-run in it. `re.search` for `(\d+\.\d+|\d+)` is
                # unanchored and sign-blind, so it CHOSE the token and the
                # reading only ever saw what it was handed: driven,
                # `CONFIDENCE: 1 of 5 confluence signals aligned, 0.2` gave up
                # the `1` and booked a parsed 1.0 -- the maximum, off the
                # weakest reading there is -- and `CONFIDENCE: -0.85` gave up
                # the `0.85` with its sign discarded. A guard one layer too
                # late is not a guard.
                match = re.match(r'^\s*(?:CONFIDENCE\b[:\s]*)?(\S+)\s*$',
                                 rest, re.IGNORECASE)
                conf = confidence_on_record(match.group(1)) if match else None
                if conf is not None:
                    result["confidence"] = conf
                    conf_read = True
            elif upper.startswith("REASONING"):
                rest = line_clean.split(":", 1)[-1] if ":" in line_clean else line_clean
                result["reasoning"] = rest.strip()
        # `conf_read` rather than a count of fields: a CONFIDENCE line nobody
        # could read and NO confidence line at all both left the 0.0 the result
        # was initialised with, and both were reported as parsed. The old
        # `parsed_fields >= 2` is not restated -- a direction plus a read
        # confidence is already two fields, so it could not fail on its own,
        # and a clause no input can reach is a claim that there is a check.
        result["_parsed"] = result["direction"] is not None and conf_read
        if not result["_parsed"] and result["direction"] is not None:
            result["_parse_fail"] = "confidence"
        return result

    async def scan_read(self, signal: MarketSignal,
                        candles: list) -> Optional[dict]:
        """Directional read for the market SCANNER, driven by the SAME engine
        that decides trades — real indicators, regime detection, the full
        confluence electorate and the analyzer's own rule-based thesis — so the
        /scan card's direction and score agree with the per-asset analysis
        instead of a divergent naive RSI heuristic.

        Deliberately runs WITHOUT the LLM (fast, free, deterministic — it calls
        _rule_based_thesis directly, exactly the fallback the live analyzer uses
        when no LLM is configured) and WITHOUT side effects: no audit rows, no
        _record_no_trade, no _last_rejection_diag mutation, no learning writes.
        The only stateful call, _detect_regime, mutates per-symbol smoothing
        state the LIVE path relies on, so its two containers are snapshotted and
        restored — the scan leaves zero footprint on the trading analyzer.

        Returns {direction, score, regime, confluence} (direction may be None
        when the thesis is ambiguous), or None on insufficient/invalid data.
        Fail-safe: any error returns None so the caller falls back to its own
        heuristic rather than dropping the symbol.
        """
        try:
            if not candles or len(candles) < CONFIG.analyzer.min_candles:
                return None
            arr = np.asarray(candles, dtype=float)
            if arr.ndim != 2 or arr.shape[1] < 6:
                return None
            times = arr[:, 0]; opens = arr[:, 1]; highs = arr[:, 2]
            lows = arr[:, 3]; closes = arr[:, 4]; volumes = arr[:, 5]

            indicators = self._compute_indicators(
                highs, lows, closes, volumes, opens=opens, times=times)
            if indicators is None:
                return None

            # Same candlestick + geometric pattern enrichment the full pipeline
            # feeds to the confluence voters and the thesis (these are among the
            # most influential voters, so omitting them would reintroduce drift).
            try:
                cp = _detect_candlestick_patterns(opens, highs, lows, closes)
                if cp:
                    indicators["candle_patterns"] = cp
                    bull = [k for k, v in cp.items() if v == "bullish"]
                    bear = [k for k, v in cp.items() if v == "bearish"]
                    indicators["candle_bullish_count"] = len(bull)
                    indicators["candle_bearish_count"] = len(bear)
                    indicators["candle_bullish_strength"] = round(
                        sum(_CANDLE_STRENGTH.get(k, 1.0) for k in bull), 2)
                    indicators["candle_bearish_strength"] = round(
                        sum(_CANDLE_STRENGTH.get(k, 1.0) for k in bear), 2)
            except Exception as _sp_exc:
                note_signal_path_error("analyzer.scan_read_candle_patterns", _sp_exc)
            try:
                gp = scan_all_chart_patterns(
                    opens, highs, lows, closes, volumes=volumes,
                )
                if gp:
                    # Parity (tuning audit): derive the TYPED pattern keys so
                    # the pattern-family voters fire in /scan scoring exactly
                    # as in analyze() — storing only the raw list silenced
                    # every one of them here.
                    Analyzer._extract_pattern_indicators(indicators, gp)
            except Exception as _sp_exc:
                note_signal_path_error("analyzer.scan_read_chart_patterns", _sp_exc)

            # Regime: snapshot + restore the smoothing state so the scanner
            # never perturbs the live analyzer's per-symbol regime history.
            _hist_snapshot = list(self._regime_history)
            _regimes_snapshot = dict(self._current_regimes)
            try:
                regime = self._detect_regime(indicators, signal.symbol)
            finally:
                self._regime_history = _hist_snapshot
                self._current_regimes = _regimes_snapshot
            indicators["regime"] = regime.value

            confluence = self._score_confluence(indicators, regime, signal)
            indicators["confluence"] = confluence

            thesis = self._rule_based_thesis(signal, indicators)
            score_from_confluence = round(abs(confluence - 0.5) * 2, 3)
            if not thesis or not thesis.get("direction"):
                return {"direction": None, "score": score_from_confluence,
                        "regime": regime.value, "confluence": round(confluence, 3)}

            direction = thesis["direction"]
            conf = float(thesis.get("confidence", score_from_confluence))
            # Same counter-trend awareness the analyzer applies to confidence:
            # fading a strong trend is penalised (analyze() lines ~1118-1129).
            if (regime == Regime.TREND_UP and direction == "SHORT") or \
               (regime == Regime.TREND_DOWN and direction == "LONG"):
                conf *= 0.5
            return {"direction": direction,
                    "score": round(max(0.0, min(1.0, conf)), 3),
                    "regime": regime.value, "confluence": round(confluence, 3)}
        except Exception as exc:
            system_log.debug("scan_read failed for %s: %s", signal.symbol, exc)
            return None

    @staticmethod
    def _rule_based_thesis(signal: MarketSignal, ind: dict) -> dict:
        """
        Deterministic fallback using confluence scoring and regime detection.
        More sophisticated than simple RSI threshold.
        Incorporates candlestick patterns, OBV trend, and Fibonacci zone.
        """
        confluence = ind.get("confluence", 0.5)
        regime = ind.get("regime", "UNKNOWN")
        rsi = ind.get("rsi", 50)
        macd_hist = ind.get("macd_histogram", 0)
        adx = ind.get("adx", 0)
        obv_trend = ind.get("obv_trend", "neutral")
        fib_zone = ind.get("fib_zone", "")
        candle_patterns = ind.get("candle_patterns", {})

        # Direction from confluence (>0.5 = bullish, <0.5 = bearish)
        # EXPANSION regime narrows the ambiguous zone — these are high-probability setups
        is_expansion = regime == "EXPANSION"
        bull_thresh = 0.52 if is_expansion else 0.55
        bear_thresh = 0.48 if is_expansion else 0.45

        if confluence > bull_thresh:
            direction = "LONG"
        elif confluence < bear_thresh:
            direction = "SHORT"
        elif rsi < 35:
            direction = "LONG"
        elif rsi > 65:
            direction = "SHORT"
        elif macd_hist > 0 and confluence >= 0.50:
            direction = "LONG"   # MACD tiebreaker: positive histogram + slight bullish lean
        elif macd_hist < 0 and confluence <= 0.50:
            direction = "SHORT"  # MACD tiebreaker: negative histogram + slight bearish lean
        else:
            return None  # ambiguous confluence + neutral RSI + no MACD signal -- no signal

        # Confidence from confluence strength + regime clarity
        conf_base = abs(confluence - 0.5) * 2  # 0-1 scale of confluence strength
        regime_bonus = 0.1 if regime in ("TREND_UP", "TREND_DOWN", "EXPANSION") else 0
        spike_bonus = 0.1 if signal.volume_spike else 0
        adx_bonus = 0.05 if adx > 25 else 0

        # New indicator bonuses
        obv_bonus = 0.05 if (
            (obv_trend == "rising" and direction == "LONG") or
            (obv_trend == "falling" and direction == "SHORT")
        ) else 0

        # Fib level support — direction-aware (audit fix #4): the zone reads
        # against the dominant leg, so a deep retrace supports LONG only on an
        # up-leg and SHORT on a down-leg.
        fib_trend = ind.get("fib_trend", "up")
        fib_bonus = 0.0
        if fib_zone in ("618_786", "below_786"):
            if fib_trend == "up" and direction == "LONG":
                fib_bonus = 0.08  # deep retracement of an up-leg supports long
            elif fib_trend == "down" and direction == "SHORT":
                fib_bonus = 0.08  # deep bounce in a down-leg supports short
        elif fib_zone == "above_236":
            if fib_trend == "up" and direction == "SHORT":
                fib_bonus = 0.05  # near swing high supports short
            elif fib_trend == "down" and direction == "LONG":
                fib_bonus = 0.05  # near swing low supports long

        # Candlestick pattern bonus
        bull_patterns = sum(1 for v in candle_patterns.values() if v == "bullish")
        bear_patterns = sum(1 for v in candle_patterns.values() if v == "bearish")
        candle_bonus = 0.0
        if direction == "LONG" and bull_patterns > bear_patterns:
            candle_bonus = min(0.10, bull_patterns * 0.05)
        elif direction == "SHORT" and bear_patterns > bull_patterns:
            candle_bonus = min(0.10, bear_patterns * 0.05)

        # LB-5 FIX: The 0.35 floor was too high — neutral confluence (conf_base=0)
        # produced 0.35+ confidence that could pass the 0.5 threshold after blending.
        # Use 0.20 base so weak signals stay below the filter threshold.
        confidence = min(1.0, conf_base * 0.5 + 0.20 + regime_bonus + spike_bonus + adx_bonus + obv_bonus + fib_bonus + candle_bonus)

        # Build pattern summary
        pattern_str = ", ".join(f"{k}({v})" for k, v in candle_patterns.items()) if candle_patterns else "none"

        reasoning = (
            f"Regime={regime}, RSI={rsi:.1f}, MACD_hist={macd_hist:.4f}, "
            f"ADX={adx:.1f}, confluence={confluence:.2f}, "
            f"vol_spike={signal.volume_spike}, OBV={obv_trend}, "
            f"fib_zone={fib_zone}, patterns=[{pattern_str}]"
        )
        return {"direction": direction, "confidence": round(confidence, 2), "reasoning": reasoning}


# ── Utility functions ─────────────────────────────────────────────
# _ema and _compute_adx are now in bot.core.ta_utils
# Re-exported at module level for backward compatibility


def _compute_obv(closes: np.ndarray, volumes: np.ndarray) -> np.ndarray:
    """On-Balance Volume: cumulative volume weighted by price direction."""
    obv = np.zeros(len(closes))
    obv[0] = volumes[0]
    for i in range(1, len(closes)):
        if closes[i] > closes[i - 1]:
            obv[i] = obv[i - 1] + volumes[i]
        elif closes[i] < closes[i - 1]:
            obv[i] = obv[i - 1] - volumes[i]
        else:
            obv[i] = obv[i - 1]
    return obv


def _compute_fibonacci(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray) -> dict:
    """
    Direction-aware Fibonacci retracement over the last 50 bars (audit fix #4).

    The dominant leg is inferred from the ORDER of the extremes in the window:
    swing low before swing high = an up-leg (retracement measured DOWN from the
    high — the legacy behaviour); swing high before swing low = a down-leg
    (retracement measured UP from the low). ``fib_zone`` always describes how
    deep price has retraced the dominant leg, so ``618_786``/``below_786`` mean
    "deep retracement" in BOTH framings and consumers interpret the zone
    together with ``fib_trend`` ("up"/"down").

    With FIB_DIRECTION_AWARE_ENABLED=false the legacy bullish-only framing is
    used regardless of leg order.
    """
    lookback = min(50, len(highs))
    seg_h = highs[-lookback:]
    seg_l = lows[-lookback:]

    swing_high = float(np.max(seg_h))
    swing_low = float(np.min(seg_l))
    diff = swing_high - swing_low

    if diff <= 0:
        return {"fib_swing_high": swing_high, "fib_swing_low": swing_low}

    trend = "up"
    if getattr(CONFIG.analyzer, "fib_direction_aware_enabled", False):
        idx_high = int(np.argmax(seg_h))
        idx_low = int(np.argmin(seg_l))
        if idx_high < idx_low:
            trend = "down"

    if trend == "up":
        # Up-leg: levels descend from the swing high (legacy formula).
        levels = {r: swing_high - r * diff for r in (0.236, 0.382, 0.5, 0.618, 0.786)}
    else:
        # Down-leg: price retraces UP from the swing low.
        levels = {r: swing_low + r * diff for r in (0.236, 0.382, 0.5, 0.618, 0.786)}

    fib_levels = {
        "fib_swing_high": record_level(swing_high),
        "fib_swing_low": record_level(swing_low),
        "fib_trend": trend,
        "fib_236": record_level(levels[0.236]),
        "fib_382": record_level(levels[0.382]),
        "fib_500": record_level(levels[0.5]),
        "fib_618": record_level(levels[0.618]),
        "fib_786": record_level(levels[0.786]),
    }

    # Zone = how deep price has retraced the dominant leg (0 = at the leg's
    # end, 1 = fully retraced). Identical to the legacy ladder for up-legs.
    price = float(closes[-1])
    if trend == "up":
        retrace = (swing_high - price) / diff
    else:
        retrace = (price - swing_low) / diff
    if retrace <= 0.236:
        fib_levels["fib_zone"] = "above_236"
    elif retrace <= 0.382:
        fib_levels["fib_zone"] = "236_382"
    elif retrace <= 0.500:
        fib_levels["fib_zone"] = "382_500"
    elif retrace <= 0.618:
        fib_levels["fib_zone"] = "500_618"
    elif retrace <= 0.786:
        fib_levels["fib_zone"] = "618_786"
    else:
        fib_levels["fib_zone"] = "below_786"

    return fib_levels


# Relative evidential strength per candlestick pattern (audit fix #14):
# three-candle formations outrank two-candle ones, which outrank single bars.
_CANDLE_STRENGTH: dict = {
    "three_white_soldiers": 1.5, "three_black_crows": 1.5,
    "morning_star": 1.4, "evening_star": 1.4,
    "bullish_engulfing": 1.2, "bearish_engulfing": 1.2,
    "marubozu": 1.1,
    "bullish_harami": 1.0, "bearish_harami": 1.0,
    "tweezer_top": 1.0, "tweezer_bottom": 1.0,
    "hammer": 1.0, "shooting_star": 1.0,
    "dragonfly_doji": 1.0, "gravestone_doji": 1.0,
}


def _detect_candlestick_patterns(
    opens: np.ndarray, highs: np.ndarray, lows: np.ndarray, closes: np.ndarray,
) -> dict:
    """
    Detect common candlestick patterns on the last few bars.
    Returns a dict with pattern names and signals (bullish/bearish/neutral).
    """
    patterns: dict = {}
    if len(opens) < 3:
        return patterns

    # Use last 3 bars for multi-bar patterns
    o, h, l, c = opens[-3:], highs[-3:], lows[-3:], closes[-3:]

    # Trend context (audit fix #13): reversal patterns need something to
    # reverse — a hammer in an uptrend or a shooting star in a downtrend is
    # geometry without meaning. Slope of the closes preceding the pattern
    # decides: -1 downtrend, +1 uptrend, 0 flat/unknown. When the flag is off
    # (or history is too short) context stays 0 and behaviour is legacy.
    trend_ctx = 0
    if (getattr(CONFIG.analyzer, "candle_trend_context_enabled", False)
            and len(closes) >= 10):
        _ctx = closes[-10:-2]  # bars before the pattern's final two candles
        _c0, _c1 = float(_ctx[0]), float(_ctx[-1])
        if _c0 > 0:
            if _c1 < _c0 * 0.995:
                trend_ctx = -1
            elif _c1 > _c0 * 1.005:
                trend_ctx = 1
    _ctx_on = getattr(CONFIG.analyzer, "candle_trend_context_enabled", False)

    body = c - o  # positive = bullish candle
    abs_body = np.abs(body)
    upper_wick = h - np.maximum(o, c)
    lower_wick = np.minimum(o, c) - l
    candle_range = h - l

    # -- Single-bar patterns (on last candle) --
    last_body = float(abs_body[-1])
    last_range = float(candle_range[-1])
    last_upper = float(upper_wick[-1])
    last_lower = float(lower_wick[-1])

    if last_range > 0:
        body_pct = last_body / last_range

        # Doji: body < 10% of range
        if body_pct < 0.10:
            patterns["doji"] = "neutral"
            # Long-legged doji: violent two-sided auction (both wicks long).
            # Neutral like the plain doji (display/LLM context, no vote) but
            # named — on higher degrees it marks a battle zone, not drift.
            if (last_upper >= 0.35 * last_range
                    and last_lower >= 0.35 * last_range):
                patterns["long_legged_doji"] = "neutral"

        # Directional doji (audit fix): a plain doji is neutral (display only),
        # but the dragonfly/gravestone variants carry direction — a dragonfly
        # at a downtrend low is buyers rejecting lower prices; a gravestone at
        # an uptrend high is the mirror. Gated by the same trend context as
        # hammer/shooting star so the geometry appears where it means reversal.
        if body_pct <= 0.10:
            if (last_lower >= 0.6 * last_range and last_upper <= 0.10 * last_range
                    and (not _ctx_on or trend_ctx == -1)):
                patterns["dragonfly_doji"] = "bullish"
            if (last_upper >= 0.6 * last_range and last_lower <= 0.10 * last_range
                    and (not _ctx_on or trend_ctx == 1)):
                patterns["gravestone_doji"] = "bearish"

        # Hammer: small body at top, long lower wick (>= 2x body). With trend
        # context on, it must appear in a DOWNTREND (it is a bottom reversal).
        if last_lower >= 2 * last_body and last_upper < last_body and body_pct < 0.4:
            if not _ctx_on or trend_ctx == -1:
                patterns["hammer"] = "bullish"

        # Shooting Star: small body at bottom, long upper wick (>= 2x body).
        # With trend context on, it must appear in an UPTREND (top reversal).
        if last_upper >= 2 * last_body and last_lower < last_body and body_pct < 0.4:
            if not _ctx_on or trend_ctx == 1:
                patterns["shooting_star"] = "bearish"

        # Spinning Top: small body, moderate wicks on both sides
        if body_pct < 0.25 and last_upper > 0.25 * last_range and last_lower > 0.25 * last_range:
            patterns["spinning_top"] = "neutral"

        # Marubozu: body is nearly entire range (>90%)
        if body_pct > 0.90:
            patterns["marubozu"] = "bullish" if float(body[-1]) > 0 else "bearish"

    # -- Two-bar patterns (bars -2 and -1) --
    prev_body = float(body[-2])
    curr_body = float(body[-1])
    prev_abs = float(abs_body[-2])
    curr_abs = float(abs_body[-1])

    # Trend-context suppression for reversal patterns (audit fix): a bullish
    # reversal (engulfing / morning star / soldiers) printed INTO an
    # established uptrend has nothing to reverse — suppress only when the
    # context is OPPOSITE (lenient: flat/unknown context keeps legacy firing).
    _suppress_bull = _ctx_on and trend_ctx == 1
    _suppress_bear = _ctx_on and trend_ctx == -1

    # Bullish Engulfing: prev bearish, current bullish wraps prev entirely
    if prev_body < 0 and curr_body > 0 and curr_abs > prev_abs and not _suppress_bull:
        if float(c[-1]) > float(o[-2]) and float(o[-1]) < float(c[-2]):
            patterns["bullish_engulfing"] = "bullish"

    # Bearish Engulfing: prev bullish, current bearish wraps prev entirely
    if prev_body > 0 and curr_body < 0 and curr_abs > prev_abs and not _suppress_bear:
        if float(c[-1]) < float(o[-2]) and float(o[-1]) > float(c[-2]):
            patterns["bearish_engulfing"] = "bearish"

    # Bullish Harami: prev large bearish, current small bullish inside
    if prev_body < 0 and curr_body > 0 and curr_abs < prev_abs * 0.5:
        if float(c[-1]) < float(o[-2]) and float(o[-1]) > float(c[-2]):
            patterns["bullish_harami"] = "bullish"

    # Bearish Harami: prev large bullish, current small bearish inside
    if prev_body > 0 and curr_body < 0 and curr_abs < prev_abs * 0.5:
        if float(c[-1]) > float(o[-2]) and float(o[-1]) < float(c[-2]):
            patterns["bearish_harami"] = "bearish"

    # Tweezer Top: two consecutive bars with nearly equal highs
    if abs(float(h[-1]) - float(h[-2])) < 0.001 * float(h[-1]):
        if prev_body > 0 and curr_body < 0:
            patterns["tweezer_top"] = "bearish"

    # Tweezer Bottom: two consecutive bars with nearly equal lows
    if abs(float(l[-1]) - float(l[-2])) < 0.001 * float(l[-1]):
        if prev_body < 0 and curr_body > 0:
            patterns["tweezer_bottom"] = "bullish"

    # -- Three-bar patterns --
    # Morning/Evening Star. Crypto trades 24/7 so the textbook "gap" almost
    # never prints; the meaningful confirmation (audit fix #13) is that the
    # third candle closes back INTO the first candle's body (beyond its
    # midpoint) — without it, any small middle bar plus a bounce qualifies.
    b0, b1, b2 = float(body[-3]), float(body[-2]), float(body[-1])
    a0, a1, a2 = float(abs_body[-3]), float(abs_body[-2]), float(abs_body[-1])
    _body0_mid = (float(o[-3]) + float(c[-3])) / 2.0
    if b0 < 0 and a0 > 0 and a1 < a0 * 0.3 and b2 > 0 and a2 > a0 * 0.5 and not _suppress_bull:
        if not _ctx_on or float(c[-1]) > _body0_mid:
            patterns["morning_star"] = "bullish"

    if b0 > 0 and a0 > 0 and a1 < a0 * 0.3 and b2 < 0 and a2 > a0 * 0.5 and not _suppress_bear:
        if not _ctx_on or float(c[-1]) < _body0_mid:
            patterns["evening_star"] = "bearish"

    # Three White Soldiers / Black Crows (audit fix): monotone closes alone
    # let three +0.01% drifts fire the TOP-strength (1.5) pattern in any slow
    # trend. Standard definition requires three LONG bodies — each body >= 60%
    # of its own bar range AND >= the average body of the preceding ~10 bars —
    # with each candle opening within the previous candle's body.
    _avg_hist = np.abs(closes[:-3] - opens[:-3])[-10:]
    _avg_body = float(np.mean(_avg_hist)) if len(_avg_hist) > 0 else 0.0

    def _long_body(i: int) -> bool:
        rng = float(candle_range[i])
        ab = float(abs_body[i])
        if rng <= 0 or ab < 0.6 * rng:
            return False
        return _avg_body <= 0 or ab >= _avg_body

    def _opens_in_prev_body(i: int) -> bool:
        lo = min(float(o[i - 1]), float(c[i - 1]))
        hi = max(float(o[i - 1]), float(c[i - 1]))
        return lo <= float(o[i]) <= hi

    _long3 = _long_body(-3) and _long_body(-2) and _long_body(-1)
    _staircase = _opens_in_prev_body(-2) and _opens_in_prev_body(-1)

    # Three White Soldiers: three consecutive long bullish candles with higher
    # closes, each opening within the prior body (a reversal from a downtrend
    # — suppressed when the context is already an uptrend).
    if b0 > 0 and b1 > 0 and b2 > 0 and _long3 and _staircase and not _suppress_bull:
        if float(c[-2]) > float(c[-3]) and float(c[-1]) > float(c[-2]):
            patterns["three_white_soldiers"] = "bullish"

    # Three Black Crows: three consecutive long bearish candles with lower
    # closes, each opening within the prior body (top reversal — suppressed
    # when the context is already a downtrend).
    if b0 < 0 and b1 < 0 and b2 < 0 and _long3 and _staircase and not _suppress_bear:
        if float(c[-2]) < float(c[-3]) and float(c[-1]) < float(c[-2]):
            patterns["three_black_crows"] = "bearish"

    return patterns


# Strong single/two-bar reversal patterns that oppose a pullback-limit entry.
# Kept deliberately narrow (engulfing + pin bar + directional doji + marubozu)
# — the classic "reversal at the fill zone" shapes the veto targets.
_CANDLE_VETO_LONG = ("bearish_engulfing", "shooting_star", "gravestone_doji")
_CANDLE_VETO_SHORT = ("bullish_engulfing", "hammer", "dragonfly_doji")


def candle_entry_veto(patterns: dict, direction) -> Optional[str]:
    """Return a veto reason when the last closed bar prints a strong reversal
    pattern OPPOSING a pullback-limit entry, else None. Pure + harness-sweepable
    — takes the pattern dict from ``_detect_candlestick_patterns`` and the trade
    direction. LONG is vetoed by bearish reversals (and a bearish marubozu);
    SHORT by the bullish mirror. Empty/None patterns → no veto."""
    if not patterns:
        return None
    is_long = getattr(direction, "value", str(direction)).upper() == "LONG"
    opposing = _CANDLE_VETO_LONG if is_long else _CANDLE_VETO_SHORT
    hits = [p for p in opposing if p in patterns]
    maru = patterns.get("marubozu")
    if is_long and maru == "bearish":
        hits.append("bearish_marubozu")
    elif (not is_long) and maru == "bullish":
        hits.append("bullish_marubozu")
    if hits:
        return f"CANDLE_VETO: opposing reversal {', '.join(sorted(hits))}"
    return None


# Higher wave degrees carry more evidential weight for candle formations too:
# a 1d engulfing summarizes 24x the order flow of a 1h one.
_CANDLE_DEGREE_WEIGHT = {"15m": 0.7, "1h": 1.0, "4h": 1.3, "1d": 1.5}


def mtf_candle_map(mtf_candles: dict) -> dict:
    """Run the candlestick detector on the last CLOSED bars of EVERY supplied
    timeframe and produce a cross-degree agreement read.

    Per timeframe: net = strength-weighted (bull − bear) / (bull + bear)
    using ``_CANDLE_STRENGTH`` — the same normalization the primary-degree
    confluence vote uses. Degrees are then combined with
    ``_CANDLE_DEGREE_WEIGHT`` (a 1d formation outranks a 15m one) into an
    ``alignment`` in [-1, 1].

    Also records, for the HIGHER degrees (4h/1d), any veto-grade opposing
    reversal via ``candle_entry_veto`` so the entry veto can consult the
    degree above the trade, not just the primary bar.

    Returns ``{"by_tf": {tf: {"patterns", "net"}}, "alignment", "n_timeframes",
    "htf_veto": {"LONG": reason|None, "SHORT": reason|None}}``.
    Pure math; never raises; empty input yields a neutral map.
    """
    by_tf: dict = {}
    num = 0.0
    den = 0.0
    htf_veto: dict = {"LONG": None, "SHORT": None}
    for tf, series in (mtf_candles or {}).items():
        try:
            if not series or len(series) < 12:
                continue
            arr = np.asarray(series, dtype=float)
            opens, highs = arr[:, 1], arr[:, 2]
            lows, closes = arr[:, 3], arr[:, 4]
            pats = _detect_candlestick_patterns(opens, highs, lows, closes)
            if not pats:
                continue
            bull = sum(_CANDLE_STRENGTH.get(k, 1.0)
                       for k, v in pats.items() if v == "bullish")
            bear = sum(_CANDLE_STRENGTH.get(k, 1.0)
                       for k, v in pats.items() if v == "bearish")
            net = (bull - bear) / max(bull + bear, 1e-9) if (bull or bear) else 0.0
            w = _CANDLE_DEGREE_WEIGHT.get(tf, 1.0)
            num += w * net
            den += w
            by_tf[tf] = {"patterns": pats, "net": round(net, 4)}
            if tf in ("4h", "1d"):
                for _dir in ("LONG", "SHORT"):
                    if htf_veto[_dir] is None:
                        _v = candle_entry_veto(pats, _dir)
                        if _v:
                            htf_veto[_dir] = f"{tf}: {_v}"
        except Exception as _sp_exc:  # noqa: BLE001 — one bad series never voids the map
            note_signal_path_error("analyzer.mtf_candle_map_series", _sp_exc)
            continue
    alignment = max(-1.0, min(1.0, (num / den) if den > 0 else 0.0))
    return {"by_tf": by_tf, "alignment": round(alignment, 4),
            "n_timeframes": len(by_tf), "htf_veto": htf_veto}


def _apply_mtf_candles(indicators: dict, mtf_candles: dict) -> None:
    """Store the cross-degree candle map as ``indicators["candle_mtf"]`` when
    at least two degrees resolved. Fail-open; mutates only on success."""
    cmap = mtf_candle_map(mtf_candles)
    if cmap.get("n_timeframes", 0) >= 2:
        indicators["candle_mtf"] = cmap



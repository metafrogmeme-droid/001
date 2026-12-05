"""The v2.1 signal for one symbol, and the rules for who may open on it.

Ported from ``runeclaw_bitget/strategy.py`` and ``stale_flip.py``
(runeclaw-bitget-bot at ``93d6c5dd``), with the two entry rules the live
engine applies around them: ``risk.stale_flip`` and
``risk.non_crypto_close_only``.

Pure functions: candles in, facts out. Nothing here does I/O, reads the clock
or builds an order. Live sizes an entry in margin; this module carries only
the 4h trend factor that sizing is multiplied by, because the card says
whether a flip goes with the trend or against it.

The levels are reference levels. Live prices its stop and its take-profit
from its own fill and rounds each to the venue's tick; these are the same
distances measured from the signal's close, unrounded.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext

from . import recipe
from .bars import Candle, build_bars, last_closed_check
from .indicators import DECIMAL_CONTEXT, MIN_BARS_PER_PERIOD, Signal, trend_side, ut_signal

#: The flip is young enough: live would still open on it.
ENTRY_OPEN = "entry_open"
#: The flip could not be dated. Live does not hold the open back (it fails
#: open and logs that the age was unknown); this is not a fresh flip.
ENTRY_OPEN_AGE_UNKNOWN = "entry_open_age_unknown"
#: The flip is older than the window: it closes the old side, opens nothing.
CLOSE_ONLY_STALE_FLIP = "close_only_stale_flip"
#: Non-crypto never opens.
CLOSE_ONLY_NON_CRYPTO = "close_only_non_crypto"


@dataclass(frozen=True, slots=True)
class SymbolView:
    """Everything the strategy derives for one symbol at one time."""

    symbol: str
    bar_ts: int
    fresh: bool
    bars: int
    signal: Signal | None
    atr_pct: Decimal | None
    trend: str | None
    ready: bool = True


@dataclass(frozen=True, slots=True)
class ExitLevels:
    """Stop and take-profit distances applied to an entry price.

    A level that would not be a price (at or below zero) is ``None``.
    """

    stop: Decimal | None
    take_profit: Decimal | None


@dataclass(frozen=True, slots=True)
class EntryRule:
    """Whether a flip is an entry at the time it was asked about.

    ``first_close_ms`` is the close of the first 15m candle on which the side
    appeared and ``open_until_ms`` the last moment live would still open on
    it. ``age_is_floor`` says the side held for the whole lookback, so the
    flip is at least that old and may be older.
    """

    state: str
    first_close_ms: int | None
    age_ms: int | None
    open_until_ms: int | None
    age_is_floor: bool = False


def evaluate_symbol(
    symbol: str,
    *,
    history: Sequence[Candle],
    quarter: Sequence[Candle],
    trend_candles: Sequence[Candle],
    now_ms: int,
) -> SymbolView:
    """Signal and 4h trend for ``symbol`` at ``now_ms``.

    ``history`` holds 1h candles, ``quarter`` 15m candles and
    ``trend_candles`` 4h candles. There is a signal only when the bars are
    current and long enough; a stale or short series gives ``None``, never
    the last signal it had.
    """
    rule = recipe.rule_for(symbol)
    series = build_bars(
        history,
        quarter,
        now_ms,
        bar_ms=rule.bar_ms,
        history_ms=rule.history_ms,
        evaluation=rule.evaluation,
    )
    ready = len(series.bars) >= recipe.ATR_PERIOD * MIN_BARS_PER_PERIOD
    signal: Signal | None = None
    if series.fresh and ready:
        signal = ut_signal(series, recipe.KV, recipe.ATR_PERIOD)
        if signal is None:
            ready = False
    atr_pct: Decimal | None = None
    if signal is not None and signal.atr > 0 and signal.close > 0:
        with localcontext(DECIMAL_CONTEXT):
            atr_pct = signal.atr / signal.close * 100
    trend = trend_side(
        trend_candles,
        now_ms,
        fast=recipe.TREND_EMA_FAST,
        slow=recipe.TREND_EMA_SLOW,
        min_bars=recipe.TREND_MIN_BARS,
    )
    return SymbolView(
        symbol=symbol,
        bar_ts=series.bar_ts,
        fresh=series.fresh,
        bars=len(series.bars),
        signal=signal,
        atr_pct=atr_pct,
        trend=trend,
        ready=ready,
    )


def trend_multiplier(side: str, trend: str | None) -> Decimal:
    """The factor with the 4h trend; the counter-trend factor against it or when it is unknown."""
    return recipe.TREND_MULT_WITH if trend == side else recipe.TREND_MULT_AGAINST


def exit_levels(side: str, entry: Decimal, atr: Decimal) -> ExitLevels:
    """The stop and the take-profit, measured in ATR from ``entry``, unrounded."""
    if side not in (recipe.LONG, recipe.SHORT):
        raise ValueError(f"unknown side {side!r}")
    if entry <= 0 or atr <= 0:
        raise ValueError("levels need a positive entry and a positive ATR")
    with localcontext(DECIMAL_CONTEXT):
        if side == recipe.LONG:
            stop = entry - recipe.STOP_ATR_MULT * atr
            take_profit = entry + recipe.TP_ATR_MULT * atr
        else:
            stop = entry + recipe.STOP_ATR_MULT * atr
            take_profit = entry - recipe.TP_ATR_MULT * atr
    return ExitLevels(
        stop=stop if stop > 0 else None,
        take_profit=take_profit if take_profit > 0 else None,
    )


def first_flip_close_ms(
    *,
    history: Sequence[Candle],
    quarter: Sequence[Candle],
    rule: recipe.SymbolRule,
    now_ms: int,
    new_side: str,
    lookback_ms: int,
) -> int | None:
    """Close time of the first 15m candle at which ``new_side`` appeared.

    Walks backward from the last closed 15m candle. Returns that close time,
    or ``None`` if the new side is not showing at ``now_ms``. If every 15m
    close in the lookback is already on ``new_side``, the close at the start
    of the lookback is returned: the flip is at least that old.
    """
    last_closed = last_closed_check(now_ms)
    if lookback_ms <= 0:
        lookback_ms = recipe.CHECK_MS
    start = last_closed - (lookback_ms // recipe.CHECK_MS) * recipe.CHECK_MS
    first: int | None = None
    ts = last_closed
    while ts >= start:
        as_of = ts + recipe.CHECK_MS
        series = build_bars(
            history,
            quarter,
            as_of,
            bar_ms=rule.bar_ms,
            history_ms=rule.history_ms,
            evaluation=rule.evaluation,
        )
        signal = ut_signal(series, recipe.KV, recipe.ATR_PERIOD) if series.fresh else None
        if signal is None or signal.side != new_side:
            break
        first = as_of
        ts -= recipe.CHECK_MS
    return first


def window_state(open_until_ms: int, now_ms: int) -> str:
    """A flip is an entry up to and including its deadline, close-only after it."""
    return ENTRY_OPEN if now_ms <= open_until_ms else CLOSE_ONLY_STALE_FLIP


def entry_rule(
    symbol: str,
    *,
    history: Sequence[Candle],
    quarter: Sequence[Candle],
    now_ms: int,
    side: str,
) -> EntryRule:
    """Whether a flip to ``side`` is an entry at ``now_ms``, as live decides it.

    Non-crypto is close-only. For crypto the flip's age runs from the first
    15m close on which the side appeared to ``now_ms``: up to and including
    the maximum age it is an entry, past it the flip is close-only. A first
    close that cannot be told does not hold the open back.
    """
    rule = recipe.rule_for(symbol)
    if rule.tier != recipe.TIER_CRYPTO:
        return EntryRule(CLOSE_ONLY_NON_CRYPTO, None, None, None)
    max_age_ms = recipe.STALE_FLIP_MAX_AGE_MINUTES * recipe.MINUTE_MS
    lookback_ms = max_age_ms + max(rule.bar_ms, 2 * recipe.CHECK_MS)
    appeared = first_flip_close_ms(
        history=history,
        quarter=quarter,
        rule=rule,
        now_ms=now_ms,
        new_side=side,
        lookback_ms=lookback_ms,
    )
    if appeared is None:
        return EntryRule(ENTRY_OPEN_AGE_UNKNOWN, None, None, None)
    # The oldest close the walk can return. Reaching it means the walk ran
    # out of lookback while the side was still showing.
    floor_close = (
        last_closed_check(now_ms)
        - (lookback_ms // recipe.CHECK_MS) * recipe.CHECK_MS
        + recipe.CHECK_MS
    )
    open_until_ms = appeared + max_age_ms
    return EntryRule(
        state=window_state(open_until_ms, now_ms),
        first_close_ms=appeared,
        age_ms=now_ms - appeared,
        open_until_ms=open_until_ms,
        age_is_floor=appeared == floor_close,
    )

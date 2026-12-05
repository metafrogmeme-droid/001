"""Wilder ATR, the UT Bot trailing stop and the 4h EMA trend, in ``Decimal``.

Ported from ``runeclaw_bitget/indicators.py`` (runeclaw-bitget-bot at
``93d6c5dd``). The semantics follow the TradingView "UT Bot Alerts" script
with the close as the source:

* the true range uses the previous close (first bar: high - low);
* ATR is Wilder's RMA, seeded with the simple mean of the first ``period``
  true ranges;
* the trailing stop ratchets in the direction of the trend and jumps to the
  other side of price when price crosses it.

The side is long while the close is above the stop and short while it is
below. A result depends only on the bars passed in and not on the caller's
decimal context.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from . import recipe
from .bars import BarSeries, Candle, normalize_candles

#: The live strategy's arithmetic: 28 significant digits, banker's rounding.
DECIMAL_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)
#: A signal needs this many ATR periods of bars before it is read.
MIN_BARS_PER_PERIOD = 5


@dataclass(frozen=True, slots=True)
class UtPoint:
    """The UT Bot on one bar."""

    ts: int
    close: Decimal
    atr: Decimal
    stop: Decimal
    side: str | None


@dataclass(frozen=True, slots=True)
class Signal:
    """The UT Bot on the last bar of a series.

    ``stop`` is the UT Bot's trailing line, not a protective stop.
    ``prev_side`` and ``prev_stop`` are the bar before ``bar_ts`` (a closed
    bar), ``None`` when unknown; ``prev_stop`` is the line a flip on
    ``bar_ts`` has just crossed.
    """

    side: str
    atr: Decimal
    stop: Decimal
    close: Decimal
    bar_ts: int
    prev_side: str | None = None
    prev_stop: Decimal | None = None


def true_ranges(bars: Sequence[Candle]) -> list[Decimal]:
    """True range per bar: the first is high - low, later ones use the prior close."""
    out: list[Decimal] = []
    prev_close: Decimal | None = None
    for bar in bars:
        span = bar.high - bar.low
        if prev_close is None:
            out.append(span)
        else:
            out.append(max(span, abs(bar.high - prev_close), abs(bar.low - prev_close)))
        prev_close = bar.close
    return out


def wilder_atr(bars: Sequence[Candle], period: int) -> list[Decimal | None]:
    """ATR per bar; ``None`` until ``period`` bars are available."""
    if period < 1:
        raise ValueError("period must be >= 1")
    with localcontext(DECIMAL_CONTEXT):
        ranges = true_ranges(bars)
        out: list[Decimal | None] = [None] * len(ranges)
        if len(ranges) < period:
            return out
        atr = sum(ranges[:period], Decimal(0)) / period
        out[period - 1] = atr
        for i in range(period, len(ranges)):
            atr = (atr * (period - 1) + ranges[i]) / period
            out[i] = atr
        return out


def ut_bot(bars: Sequence[Candle], kv: Decimal, period: int) -> list[UtPoint]:
    """UT Bot trailing stop and side for every bar from the first one with an ATR."""
    if period < 2:
        raise ValueError("period must be >= 2")
    with localcontext(DECIMAL_CONTEXT):
        atrs = wilder_atr(bars, period)
        points: list[UtPoint] = []
        stop = Decimal(0)
        side: str | None = None
        for i in range(period - 1, len(bars)):
            atr = atrs[i]
            if atr is None:  # wilder_atr fills every index from period - 1
                continue
            src = bars[i].close
            prev_src = bars[i - 1].close
            loss = kv * atr
            if src > stop and prev_src > stop:
                stop = max(stop, src - loss)
            elif src < stop and prev_src < stop:
                stop = min(stop, src + loss)
            elif src > stop:
                stop = src - loss
            else:
                stop = src + loss
            if src > stop:
                side = recipe.LONG
            elif src < stop:
                side = recipe.SHORT
            points.append(UtPoint(ts=bars[i].ts, close=src, atr=atr, stop=stop, side=side))
        return points


def ut_signal(series: BarSeries, kv: Decimal, period: int) -> Signal | None:
    """The signal on the last bar of ``series``; ``None`` when history is too short."""
    if len(series.bars) < period * MIN_BARS_PER_PERIOD:
        return None
    points = ut_bot(series.bars, kv, period)
    last = points[-1]
    if last.side is None or last.atr <= 0:
        return None
    prev = points[-2] if len(points) > 1 else None
    return Signal(
        side=last.side,
        atr=last.atr,
        stop=last.stop,
        close=last.close,
        bar_ts=last.ts,
        prev_side=None if prev is None else prev.side,
        prev_stop=None if prev is None else prev.stop,
    )


def ema(values: Sequence[Decimal], period: int) -> list[Decimal]:
    """Exponential moving average seeded with the first value (``alpha = 2 / (n + 1)``)."""
    if period < 1:
        raise ValueError("period must be >= 1")
    with localcontext(DECIMAL_CONTEXT):
        alpha = Decimal(2) / (period + 1)
        out: list[Decimal] = []
        for value in values:
            # ``prev + alpha * (value - prev)`` keeps a flat series exactly flat.
            out.append(value if not out else out[-1] + alpha * (value - out[-1]))
        return out


def trend_side(
    candles: Sequence[Candle], now_ms: int, *, fast: int, slow: int, min_bars: int
) -> str | None:
    """4h trend from closed bars: long when EMA(fast) > EMA(slow), short when below.

    ``None`` when the trend cannot be trusted: too little history, the bar
    that closed most recently is missing, a bar is off the 4h grid, or the two
    averages are equal. Unknown is its own answer; it is neither side.
    """
    four_hours = recipe.FOUR_HOUR_MS
    closed = [c for c in normalize_candles(candles) if c.ts + four_hours <= now_ms]
    if len(closed) < min_bars or closed[-1].ts != now_ms // four_hours * four_hours - four_hours:
        return None
    if any(c.ts % four_hours != 0 for c in closed):
        return None
    closes = [c.close for c in closed]
    fast_now, slow_now = ema(closes, fast)[-1], ema(closes, slow)[-1]
    if fast_now > slow_now:
        return recipe.LONG
    if fast_now < slow_now:
        return recipe.SHORT
    return None

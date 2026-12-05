"""Signal bars for v2.1: UTC buckets, and a forming bar built from closed 15m candles.

Ported from ``runeclaw_bitget/indicators.py`` (runeclaw-bitget-bot at
``93d6c5dd``). The venue has no candle for every signal bar the recipe uses,
so closed bars are aggregated from 1h candles into UTC-aligned buckets (240
and 120 minutes both divide the UTC day), and an ``intrabar`` symbol adds the
bar that is still forming from the 15m candles that have closed so far.

Prices are ``Decimal``, as the live strategy computes them. Nothing here does
I/O or reads the clock: the same candles and the same ``now_ms`` give the same
bars after a restart.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import recipe


@dataclass(frozen=True, slots=True)
class Candle:
    """One candle: its open time in milliseconds and four prices."""

    ts: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class BarSeries:
    """Signal bars for one symbol, and whether they are current.

    ``bar_ts`` is the open time of the last bar in ``bars``: the forming bar
    for an ``intrabar`` symbol, the last closed bar for a ``bar_close`` one. A
    flip is announced at most once per ``bar_ts``.
    """

    bars: tuple[Candle, ...]
    bar_ts: int
    fresh: bool


def _price(value: object) -> Decimal:
    """One price as the decimal the venue printed. ``ValueError`` if it is not one.

    The exchange library hands prices over as floats. ``Decimal(0.1)`` is the
    binary expansion; the venue printed ``0.1``, and the float's shortest repr
    is that same number. A null, a NaN or a price at or below zero is refused:
    read as zero it would be a bar at 0, and every signal after it short.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError("candle price is not a number")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("candle price is not finite")
        price = Decimal(repr(value))
    else:
        try:
            price = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("candle price is not a number") from exc
    if not price.is_finite() or price <= 0:
        raise ValueError("candle price is not a positive number")
    return price


def _open_time(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("candle open time is not a number")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("candle open time is not a whole millisecond")
    return int(value)


def candles_from_rows(rows: Iterable[Sequence[object]]) -> list[Candle]:
    """Exchange rows ``[ts, open, high, low, close, ...]`` as sorted candles.

    Raises ``ValueError`` when any row is short or carries a price or a time
    that cannot be read. The whole series is refused, not the one row: a
    series with a hole would be read across as if the candle never happened.
    """
    out: list[Candle] = []
    for row in rows:
        if len(row) < 5:
            raise ValueError("candle row is shorter than open time and four prices")
        out.append(Candle(_open_time(row[0]), _price(row[1]), _price(row[2]),
                          _price(row[3]), _price(row[4])))
    return normalize_candles(out)


def normalize_candles(candles: Iterable[Candle]) -> list[Candle]:
    """Sort by open time and drop duplicate timestamps (the last one wins)."""
    by_ts = {c.ts: c for c in candles}
    return [by_ts[ts] for ts in sorted(by_ts)]


def aggregate_bars(candles: Sequence[Candle], bucket_ms: int) -> list[Candle]:
    """Merge candles into UTC-aligned buckets of ``bucket_ms``."""
    out: list[Candle] = []
    for candle in normalize_candles(candles):
        bucket = candle.ts // bucket_ms * bucket_ms
        if out and out[-1].ts == bucket:
            prev = out[-1]
            out[-1] = Candle(
                ts=bucket,
                open=prev.open,
                high=max(prev.high, candle.high),
                low=min(prev.low, candle.low),
                close=candle.close,
            )
        else:
            out.append(Candle(bucket, candle.open, candle.high, candle.low, candle.close))
    return out


def last_closed_check(now_ms: int) -> int:
    """Open time of the most recently closed 15m candle."""
    return now_ms // recipe.CHECK_MS * recipe.CHECK_MS - recipe.CHECK_MS


def current_bar_ts(now_ms: int, bar_ms: int) -> int:
    """Open time of the signal bar that holds the most recently closed 15m candle."""
    return last_closed_check(now_ms) // bar_ms * bar_ms


def _aligned(history: Sequence[Candle], bar_ms: int, before_ts: int) -> list[Candle]:
    """History strictly before ``before_ts``, without a leading partial bucket."""
    candles = [c for c in normalize_candles(history) if c.ts < before_ts]
    start = next((i for i, c in enumerate(candles) if c.ts % bar_ms == 0), len(candles))
    return candles[start:]


def build_bars(
    history: Sequence[Candle],
    quarter: Sequence[Candle],
    now_ms: int,
    *,
    bar_ms: int,
    history_ms: int,
    evaluation: str,
) -> BarSeries:
    """The series a signal is read on at ``now_ms``.

    ``history`` holds candles of ``history_ms`` and ``quarter`` 15m candles.

    * ``intrabar``: closed bars come from history strictly before the current
      bar. The current bar is assembled from the 15m candles that have
      already closed, so on a bar boundary it is the complete bar and in
      between it is the bar as it stands. A candle that is still open is never
      read. ``fresh`` is false when the newest closed 15m candle is missing.
    * ``bar_close``: only bars that have fully closed are used. ``fresh`` is
      false unless the bar that closed most recently is present and complete.
    """
    if bar_ms % history_ms != 0 or history_ms % recipe.CHECK_MS != 0:
        raise ValueError("bar size must be a multiple of the history interval")
    last_closed = last_closed_check(now_ms)
    if evaluation == recipe.INTRABAR:
        bar_ts = current_bar_ts(now_ms, bar_ms)
        closed = aggregate_bars(_aligned(history, bar_ms, bar_ts), bar_ms)
        current = [c for c in normalize_candles(quarter) if bar_ts <= c.ts <= last_closed]
        fresh = bool(current) and current[-1].ts == last_closed
        return BarSeries(
            bars=tuple(closed + aggregate_bars(current, bar_ms)), bar_ts=bar_ts, fresh=fresh)
    if evaluation != recipe.BAR_CLOSE:
        raise ValueError(f"unknown evaluation {evaluation!r}")

    closed_end = (last_closed + recipe.CHECK_MS) // bar_ms * bar_ms
    bar_ts = closed_end - bar_ms
    candles = _aligned(history, bar_ms, closed_end)
    per_bar = bar_ms // history_ms
    tail = [c.ts for c in candles[-per_bar:]]
    fresh = tail == [bar_ts + i * history_ms for i in range(per_bar)]
    return BarSeries(bars=tuple(aggregate_bars(candles, bar_ms)), bar_ts=bar_ts, fresh=fresh)

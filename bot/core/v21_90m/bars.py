"""The 90m checker's windows and bars.

* The 15m window: the last 400 candles that have closed (``ts + 15m <= now``).
* The 4h window: the last 120 candles that have closed.
* 90m bars: UTC-aligned buckets of those 15m candles, the bucket still forming
  included. A bucket is closed when it holds six candles and has ended. The
  oldest bucket of the window may be partial; it is kept, as the checker
  keeps it.

The candles and the bucket arithmetic are the 4h package's
(``bot.core.v21.bars``); only the windows and the closed flag are new here.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from bot.core.v21.bars import Candle, aggregate_bars, last_closed_check, normalize_candles

from . import recipe


@dataclass(frozen=True, slots=True)
class NinetyBars:
    """90m bars, oldest first, and whether each one is closed."""

    bars: tuple[Candle, ...]
    closed: tuple[bool, ...]


def _closed(candles: Sequence[Candle], step_ms: int, now_ms: int) -> list[Candle]:
    return [c for c in normalize_candles(candles) if c.ts + step_ms <= now_ms]


def quarter_window(candles: Sequence[Candle], now_ms: int) -> list[Candle]:
    """The last 400 closed 15m candles at ``now_ms``. A candle still open is never read."""
    return _closed(candles, recipe.CHECK_MS, now_ms)[-recipe.WINDOW_QUARTERS:]


def trend_window(candles: Sequence[Candle], now_ms: int) -> list[Candle]:
    """The last 120 closed 4h candles at ``now_ms``."""
    return _closed(candles, recipe.FOUR_HOUR_MS, now_ms)[-recipe.TREND_BARS:]


def newest_quarter_present(window: Sequence[Candle], now_ms: int) -> bool:
    """Whether the 15m candle that closed most recently is in ``window``.

    The checker does not ask; a reading without it is the reading of an
    earlier close, so this view does not call it current.
    """
    return bool(window) and window[-1].ts == last_closed_check(now_ms)


def ninety_bars(window: Sequence[Candle], now_ms: int) -> NinetyBars:
    """``window``'s 15m candles as UTC 90m bars, the forming one included."""
    candles = normalize_candles(window)
    bars = aggregate_bars(candles, recipe.BAR_MS)
    counts: dict[int, int] = {}
    for c in candles:
        bucket = c.ts // recipe.BAR_MS * recipe.BAR_MS
        counts[bucket] = counts.get(bucket, 0) + 1
    closed = tuple(
        counts.get(bar.ts) == recipe.QUARTERS_PER_BAR and bar.ts + recipe.BAR_MS <= now_ms
        for bar in bars
    )
    return NinetyBars(bars=tuple(bars), closed=closed)

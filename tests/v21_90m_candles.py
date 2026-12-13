"""Hand-made candles for the 90m tests, small enough to work out by hand.

Shared by ``tests/test_v21_90m_signal.py``, ``tests/test_v21_90m_snapshot.py``
and the surfaces' tests, so each one reads the same market.
"""
from __future__ import annotations

from decimal import Decimal

from bot.core.v21.bars import Candle
from bot.core.v21_90m import recipe

Q = recipe.CHECK_MS
BAR = recipe.BAR_MS
H4 = recipe.FOUR_HOUR_MS
#: 1 Dec 2026, 00:00 UTC: on the 90m grid (the UTC day holds sixteen 90m bars).
T0 = 1796083200000


def candle(ts: int, o, h, l, c) -> Candle:  # noqa: E741 - the four prices, as named
    return Candle(ts, Decimal(o), Decimal(h), Decimal(l), Decimal(c))


def flat_quarters(count: int, start: int = T0) -> list[Candle]:
    return [candle(start + i * Q, 100, 101, 99, 100) for i in range(count)]


def flat_trend(count: int, now_ms: int) -> list[Candle]:
    """``count`` flat closed 4h candles, the newest one closed by ``now_ms``."""
    newest = now_ms // H4 * H4 - H4
    return [candle(newest - (count - 1 - i) * H4, 100, 101, 99, 100) for i in range(count)]


def rising_trend(count: int, now_ms: int, step: int) -> list[Candle]:
    newest = now_ms // H4 * H4 - H4
    out = []
    for i in range(count):
        close = 1000 + step * i
        out.append(candle(newest - (count - 1 - i) * H4, close, close + 1, close - 1, close))
    return out


# The hand vector. 120 flat 15m candles (o 100, h 101, l 99, c 100) from T0:
# 20 closed 90m bars, each with a true range of 2, so the ATR is 2 and the
# trail sits at 98 under a close of 100: long. Then two candles of the next
# bar: a flat one and one that falls to 90 and closes at 91. The forming bar's
# true range is 11, so its ATR is (2 * 13 + 11) / 14 = 37/14. The close (91)
# crossed the trail (98) from above, so the trail jumps to 91 + 37/14 and the
# side is short. The slope is read on the 20 closed bars, flat: 0, and the
# gate holds. The side turned on the second candle of the bar, so it was
# first seen at that candle's close, which is now.
HAND_NOW = T0 + 20 * BAR + 2 * Q


def hand_quarters() -> list[Candle]:
    return flat_quarters(120) + [
        candle(T0 + 20 * BAR, 100, 101, 99, 100),
        candle(T0 + 20 * BAR + Q, 100, 100, 90, 91),
    ]


def climb_then_drop(drop_candles: int) -> list[Candle]:
    """30 bars climbing one per 15m candle, then ``drop_candles`` falling 40 each.

    The climb's bars span about 8, so the first candle of the drop crosses
    the trail: short from ``T0 + 181 * Q``, with the gate open (the EMA climbs
    far more than 0.15 ATR in three bars).
    """
    out = []
    close = 1000
    for i in range(30 * 6):
        out.append(candle(T0 + i * Q, close, close + 2, close - 1, close + 1))
        close += 1
    for k in range(drop_candles):
        ts = T0 + (30 * 6 + k) * Q
        out.append(candle(ts, close, close + 1, close - 40, close - 39))
        close -= 39
    return out

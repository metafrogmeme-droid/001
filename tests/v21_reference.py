"""An independent float reference for the live v2.1 recipe, and a seeded market.

This module shares no code with ``bot/core/v21``. It is written from the
recipe in plain floats, the way a quick checking script would be, so that the
tests compare two separately written implementations. One number is not
written here: the take-profit multiple is read from ``recipe.TP_ATR_MULT``
(the owner's direction of 31 Dec 2026: one place holds it, and no test types
it again). The arithmetic around it is still this module's own. Adapted from
runeclaw-bitget-bot ``tests/reference_v21.py`` at ``93d6c5dd`` and moved onto
the recipe that runs live: crypto on 4h bars with the forming bar, where that
file still reads 90m. It carries no sizing: the port publishes signals only.

Rules implemented (per symbol, at one evaluation time ``now``):

* signal bars: crypto on UTC 4h bars including the bar that is still forming,
  built from the 15m candles closed so far; non-crypto on closed 120m bars;
* UT Bot with ``kv = 1.0`` on Wilder's ATR(14);
* trend: EMA20 against EMA50 on closed 4h bars; with the trend the factor is
  1.0, against it (or without a usable trend) 0.5;
* stop reference 3 ATR from the signal close, take-profit reference the
  recipe's multiple of ATR;
* a flip is an entry only while its first 15m close is at most 30 minutes
  old; non-crypto never opens.

It also holds the candle paths the tests share: a seeded random walk for all
26 pairs, and a hand-shaped path that flips at a 15m close the test chooses.
"""
from __future__ import annotations

import random
from typing import Any, Optional

from bot.core.v21 import recipe

M15 = 15 * 60_000
HOUR = 60 * 60_000
FOUR_HOURS = 4 * HOUR

CRYPTO = [
    "SOLUSDT", "ETHUSDT", "AVAXUSDT", "BNBUSDT", "NEARUSDT", "BTCUSDT",
    "SUIUSDT", "ENAUSDT", "HYPEUSDT", "ZECUSDT", "ONDOUSDT", "ARBUSDT",
    "ADAUSDT", "APTUSDT", "WIFUSDT", "UNIUSDT", "LINKUSDT", "DOTUSDT",
]
NON_CRYPTO = [
    "AMDUSDT", "NVDAUSDT", "NATGASUSDT",
    "XAUUSDT", "XAGUSDT", "QQQUSDT", "TSLAUSDT", "COINUSDT",
]
SYMBOLS = CRYPTO + NON_CRYPTO

KV = 1.0
ATR_PERIOD = 14
EMA_FAST, EMA_SLOW = 20, 50
MIN_TREND_BARS = 100
MIN_SIGNAL_BARS = 70
WITH_TREND, COUNTER_TREND = 1.0, 0.5
STOP_ATR = 3.0
TP_ATR = float(recipe.TP_ATR_MULT)
STALE_FLIP_MS = 30 * 60_000

#: What the live engine asks the venue for on every tick.
QUARTER_LIMIT = 100
WARMUP_BARS = 249
TREND_LIMIT = 300

#: The 12h-aligned start the seeded market and the shaped paths share.
START_MS = 1_700_000_000_000 // (12 * HOUR) * (12 * HOUR)

Row = list  # [ts, open, high, low, close]


def bar_minutes_of(symbol: str) -> int:
    return 240 if symbol in CRYPTO else 120


def history_limit_of(symbol: str) -> int:
    per_bar = bar_minutes_of(symbol) // 60
    return WARMUP_BARS * per_bar + per_bar


# --- candles ----------------------------------------------------------------


def resample(rows: list[Row], minutes: int) -> list[Row]:
    """Group candles into UTC-aligned buckets of ``minutes``."""
    size = minutes * 60_000
    out: list[Row] = []
    for ts, o, h, low, c in rows:
        bucket = int(ts) // size * size
        if out and out[-1][0] == bucket:
            last = out[-1]
            last[2], last[3], last[4] = max(last[2], h), min(last[3], low), c
        else:
            out.append([bucket, o, h, low, c])
    return out


def expand(rows_15m: list[Row], now: int) -> dict[str, list[Row]]:
    """What the venue serves at ``now``: every interval, forming candle included."""
    visible = [r for r in rows_15m if r[0] <= now]
    return {
        "15m": visible,
        "1H": resample(visible, 60),
        "4H": resample(visible, 240),
    }


def served(symbol: str, by_interval: dict[str, list[Row]]) -> dict[str, list[Row]]:
    """The newest candles of each interval, as many as the live engine requests."""
    return {
        "15m": by_interval["15m"][-QUARTER_LIMIT:],
        "1H": by_interval["1H"][-history_limit_of(symbol):],
        "4H": by_interval["4H"][-TREND_LIMIT:],
    }


def signal_bars(symbol: str, candles: dict[str, list[Row]], now: int) -> list[Row]:
    """The bars the UT Bot is evaluated on at ``now``."""
    size = bar_minutes_of(symbol) * 60_000
    last_closed_15m = now // M15 * M15 - M15
    if symbol in CRYPTO:
        current = last_closed_15m // size * size
        history = [r for r in candles["1H"] if r[0] < current]
        while history and int(history[0][0]) % size != 0:
            history = history[1:]
        forming = [r for r in candles["15m"] if current <= r[0] <= last_closed_15m]
        return resample(history, size // 60_000) + resample(forming, size // 60_000)
    closed_end = (last_closed_15m + M15) // size * size
    history = [r for r in candles["1H"] if r[0] < closed_end]
    while history and int(history[0][0]) % size != 0:
        history = history[1:]
    return resample(history, size // 60_000)


# --- indicators -------------------------------------------------------------


def ut_bot(bars: list[Row]) -> tuple[int, float, float]:
    """``(position, atr, trailing stop)`` on the last bar; +1 long / -1 short."""
    high = [b[2] for b in bars]
    low = [b[3] for b in bars]
    close = [b[4] for b in bars]
    true_range = [high[0] - low[0]]
    for i in range(1, len(bars)):
        true_range.append(
            max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1])))
    atr = sum(true_range[:ATR_PERIOD]) / ATR_PERIOD
    trail, position = 0.0, 0
    for i in range(ATR_PERIOD - 1, len(bars)):
        if i >= ATR_PERIOD:
            atr = (atr * (ATR_PERIOD - 1) + true_range[i]) / ATR_PERIOD
        loss = KV * atr
        src, prev = close[i], close[i - 1]
        if src > trail and prev > trail:
            trail = max(trail, src - loss)
        elif src < trail and prev < trail:
            trail = min(trail, src + loss)
        elif src > trail:
            trail = src - loss
        else:
            trail = src + loss
        if src > trail:
            position = 1
        elif src < trail:
            position = -1
    return position, atr, trail


def ema_last(values: list[float], period: int) -> float:
    alpha = 2.0 / (period + 1)
    acc = values[0]
    for value in values[1:]:
        acc = alpha * value + (1 - alpha) * acc
    return acc


def trend_of(rows_4h: list[Row], now: int) -> Optional[str]:
    closed = [r[4] for r in rows_4h if r[0] + FOUR_HOURS <= now]
    if len(closed) < MIN_TREND_BARS:
        return None
    fast, slow = ema_last(closed, EMA_FAST), ema_last(closed, EMA_SLOW)
    if fast == slow:
        return None
    return "long" if fast > slow else "short"


def side_at(symbol: str, candles: dict[str, list[Row]], now: int) -> Optional[str]:
    bars = signal_bars(symbol, candles, now)
    if len(bars) < MIN_SIGNAL_BARS:
        return None
    position, _atr, _trail = ut_bot(bars)
    return "long" if position > 0 else "short"


def first_flip_close(symbol: str, candles: dict[str, list[Row]], now: int) -> Optional[int]:
    """Close time of the first 15m candle on which today's side appeared.

    Walks back one 15m close at a time while the side stays the same, no
    further than 30 minutes plus one signal bar: past that the flip is "at
    least that old", which is all the 30-minute rule needs to know.
    """
    side = side_at(symbol, candles, now)
    if side is None:
        return None
    lookback = STALE_FLIP_MS + max(bar_minutes_of(symbol) * 60_000, 2 * M15)
    newest = now // M15 * M15            # close of the newest closed 15m candle
    oldest = newest - lookback // M15 * M15
    first = newest
    for close_time_ms in range(newest - M15, oldest - 1, -M15):
        if side_at(symbol, candles, close_time_ms) != side:
            break
        first = close_time_ms
    return first


def entry_state(symbol: str, candles: dict[str, list[Row]], now: int) -> str:
    """``open`` / ``close_only_stale_flip`` / ``close_only_non_crypto``."""
    if symbol not in CRYPTO:
        return "close_only_non_crypto"
    first = first_flip_close(symbol, candles, now)
    if first is None or now - first <= STALE_FLIP_MS:
        return "open"
    return "close_only_stale_flip"


def evaluate_one(symbol: str, candles: dict[str, list[Row]], now: int) -> dict[str, Any]:
    """Signal, trend, factor and reference levels for one symbol at ``now``."""
    bars = signal_bars(symbol, candles, now)
    if len(bars) < MIN_SIGNAL_BARS:
        raise ValueError(f"{symbol}: not enough history for the reference")
    position, atr, trail = ut_bot(bars)
    side = "long" if position > 0 else "short"
    close = bars[-1][4]
    trend = trend_of(candles["4H"], now)
    sign = 1.0 if side == "long" else -1.0
    return {
        "bar_ts": int(bars[-1][0]),
        "side": side,
        "atr": atr,
        "stop": trail,
        "close": close,
        "atr_pct": atr / close * 100,
        "trend": trend,
        "trend_mult": WITH_TREND if trend == side else COUNTER_TREND,
        "stop_ref": close - sign * STOP_ATR * atr,
        "take_profit_ref": close + sign * TP_ATR * atr,
    }


# --- a seeded synthetic market ----------------------------------------------


def synthetic_15m(index: int, seed: int, count: int, start: int = START_MS) -> list[Row]:
    """A random walk with its own volatility and drift, rounded like a venue tick."""
    rng = random.Random(seed * 1000 + index)
    places = 2 + index % 5
    # Several thousand ticks above zero, so rounding never flattens a candle.
    price = 10 ** -places * 10 ** rng.uniform(3.6, 5.0)
    volatility = 0.0008 * 2 ** rng.uniform(-1.5, 2.2)
    drift = rng.choice([-1, 1]) * volatility * rng.uniform(0.02, 0.12)
    rows: list[Row] = []
    for i in range(count):
        if i % 400 == 399:  # regime change, so trends and signals disagree somewhere
            drift = -drift * rng.uniform(0.5, 1.5)
        open_ = price
        close = max(open_ * (1 + drift + rng.gauss(0, volatility)), 10 ** -places * 50)
        high = max(open_, close) * (1 + abs(rng.gauss(0, volatility / 2)))
        low = min(open_, close) * (1 - abs(rng.gauss(0, volatility / 2)))
        open_, high, low, close = (round(v, places) for v in (open_, high, low, close))
        high, low = max(high, open_, close), min(low, open_, close)
        rows.append([start + i * M15, open_, high, low, close])
        price = close
    return rows


def synthetic_market(generator: dict[str, int], now: int) -> dict[str, dict[str, list[Row]]]:
    """Every pair's candles as the venue would serve them at ``now``."""
    return {
        symbol: served(symbol, expand(
            synthetic_15m(i, generator["seed"], generator["count"], generator["start_ms"]), now))
        for i, symbol in enumerate(SYMBOLS)
    }


# --- a path that flips where the test says ----------------------------------


def uptrend(n: int, start: float = 100.0) -> list[float]:
    """A gentle zig-zag uptrend: +0.15 then -0.10 per 15m step."""
    closes: list[float] = []
    price = start
    for i in range(n):
        price = round(price + (0.15 if i % 2 == 0 else -0.10), 2)
        closes.append(price)
    return closes


def path_rows(closes: list[float], start: int = START_MS) -> list[Row]:
    """15m candles along a path of closes: each opens where the last one closed."""
    rows: list[Row] = []
    prev = closes[0]
    for i, close in enumerate(closes):
        rows.append([start + i * M15, prev, max(prev, close), min(prev, close), close])
        prev = close
    return rows


def close_time(closes: list[float], start: int = START_MS) -> int:
    """When the last candle of the path closes."""
    return start + len(closes) * M15

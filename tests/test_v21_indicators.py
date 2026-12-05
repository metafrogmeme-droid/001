"""v2.1 indicators: Wilder ATR, the UT Bot trailing stop, and the 4h EMA trend.

Ported with ``bot/core/v21/indicators.py`` from runeclaw-bitget-bot
(``tests/test_indicators.py`` and ``tests/test_trend.py`` at ``93d6c5dd``).
The numbers are checked three ways: a vector worked out by hand, an
independent float implementation written in the Pine script's own shape, and
(in ``tests/test_v21_parity.py``) the live strategy's own functions.
"""
from __future__ import annotations

import decimal
import json
import random
from decimal import Decimal
from pathlib import Path

import pytest

from bot.core.v21 import recipe
from bot.core.v21.bars import BarSeries, Candle
from bot.core.v21.indicators import ema, trend_side, ut_bot, ut_signal, wilder_atr

FIXTURES = Path(__file__).parent / "fixtures"
D = Decimal
CHECK_MS = recipe.CHECK_MS
FOUR_HOUR_MS = recipe.FOUR_HOUR_MS
SIGNAL_BAR_MS = FOUR_HOUR_MS


def candle(ts: int, o: str, h: str, low: str, c: str) -> Candle:
    return Candle(ts, D(o), D(h), D(low), D(c))


def test_the_hand_worked_vector():
    """Six bars, period 2, kv 1. Every number below was worked out by hand.

    TR:   2, 2, 2, 5, 2, 5.5
    ATR:  -, (2+2)/2=2, (2+2)/2=2, (2+5)/2=3.5, (3.5+2)/2=2.75, (2.75+5.5)/2=4.125
    stop: bar2 close 10 > 0           -> 10 - 2      = 8      long
          bar3 close 12, both above 8 -> max(8, 10)  = 10     long
          bar4 close 8 crosses below  -> 8 + 3.5     = 11.5   short
          bar5 close 8.5, both below  -> min(11.5, 11.25) = 11.25 short
          bar6 close 13 crosses above -> 13 - 4.125  = 8.875  long
    """
    doc = json.loads((FIXTURES / "v21_utbot_hand_vector.json").read_text(encoding="utf-8"))
    bars = [Candle(b["ts"], D(b["open"]), D(b["high"]), D(b["low"]), D(b["close"]))
            for b in doc["bars"]]
    points = {p.ts: p for p in ut_bot(bars, D(doc["kv"]), int(doc["atr_period"]))}
    assert doc["expected"], "the vector has no expectations"
    for want in doc["expected"]:
        got = points[want["ts"]]
        assert got.atr == D(want["atr"]), f"atr at {want['ts']}"
        assert got.stop == D(want["stop"]), f"stop at {want['ts']}"
        assert got.side == want["side"], f"side at {want['ts']}"


def synthetic_bars(n: int, seed: int) -> list[Candle]:
    rng = random.Random(seed)
    bars: list[Candle] = []
    price = 100.0
    for i in range(n):
        open_ = price
        close = max(1.0, open_ + rng.uniform(-2.0, 2.0))
        high = max(open_, close) + rng.uniform(0.0, 1.0)
        low = min(open_, close) - rng.uniform(0.0, 1.0)
        bars.append(Candle(i * SIGNAL_BAR_MS, D(repr(round(open_, 4))), D(repr(round(high, 4))),
                           D(repr(round(low, 4))), D(repr(round(close, 4)))))
        price = float(bars[-1].close)
    return bars


def reference_ut_bot(bars: list[Candle], kv: float, period: int) -> list[tuple[float, float, int]]:
    """An independent float implementation, written in the Pine script's shape."""
    high = [float(b.high) for b in bars]
    low = [float(b.low) for b in bars]
    close = [float(b.close) for b in bars]
    tr = [high[0] - low[0]]
    for i in range(1, len(bars)):
        tr.append(max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1])))
    alpha = 1.0 / period
    rma: list = [None] * len(bars)
    rma[period - 1] = sum(tr[:period]) / period
    for i in range(period, len(bars)):
        rma[i] = alpha * tr[i] + (1 - alpha) * rma[i - 1]
    out: list[tuple[float, float, int]] = []
    trail, pos = 0.0, 0
    for i in range(period - 1, len(bars)):
        atr = rma[i]
        n_loss = kv * atr
        src, src1, trail1 = close[i], close[i - 1], trail
        if src > trail1 and src1 > trail1:
            trail = max(trail1, src - n_loss)
        elif src < trail1 and src1 < trail1:
            trail = min(trail1, src + n_loss)
        elif src > trail1:
            trail = src - n_loss
        else:
            trail = src + n_loss
        pos = 1 if src > trail else (-1 if src < trail else pos)
        out.append((atr, trail, pos))
    return out


@pytest.mark.parametrize(("seed", "kv", "period"), [(7, "1.0", 10), (11, "1.0", 14), (23, "2.5", 5)])
def test_ut_bot_matches_an_independent_float_reference(seed, kv, period):
    bars = synthetic_bars(400, seed)
    ours = ut_bot(bars, D(kv), period)
    reference = reference_ut_bot(bars, float(kv), period)
    assert len(ours) == len(reference) == len(bars) - period + 1
    for point, (atr, stop, pos) in zip(ours, reference, strict=True):
        assert float(point.atr) == pytest.approx(atr, rel=1e-9)
        assert float(point.stop) == pytest.approx(stop, rel=1e-9)
        assert point.side == (recipe.LONG if pos == 1 else recipe.SHORT)
    sides = [p.side for p in ours]
    assert recipe.LONG in sides
    assert recipe.SHORT in sides, "the series exercises both branches"


def test_atr_is_undefined_until_the_period_and_constant_for_a_constant_range():
    bars = [candle(i * SIGNAL_BAR_MS, "10", "11", "9", "10") for i in range(6)]
    assert wilder_atr(bars, 3) == [None, None, D(2), D(2), D(2), D(2)]
    assert wilder_atr(bars[:2], 3) == [None, None]
    with pytest.raises(ValueError, match="period"):
        wilder_atr(bars, 0)
    with pytest.raises(ValueError, match="period"):
        ut_bot(bars, D(1), 1)


def test_the_first_true_range_is_high_minus_low_and_later_ones_use_the_prior_close():
    bars = [candle(0, "10", "12", "9", "10"),          # 12 - 9 = 3
            candle(1, "14", "15", "14", "14.5"),       # gap up: |15 - 10| = 5 beats 15 - 14
            candle(2, "9", "9.5", "8", "9")]           # gap down: |8 - 14.5| = 6.5
    assert wilder_atr(bars, 1) == [D(3), D(5), D("6.5")]


def test_the_result_does_not_depend_on_the_global_decimal_context():
    bars = synthetic_bars(120, 3)
    expected = ut_bot(bars, D("1.0"), 10)[-1]
    with decimal.localcontext() as ctx:
        ctx.prec = 5
        ctx.rounding = decimal.ROUND_UP
        assert ut_bot(bars, D("1.0"), 10)[-1] == expected


def test_a_signal_needs_five_periods_of_bars_and_is_deterministic():
    bars = tuple(synthetic_bars(120, 5))
    series = BarSeries(bars=bars, bar_ts=bars[-1].ts, fresh=True)
    first = ut_signal(series, D("1.0"), 10)
    assert first is not None
    assert ut_signal(series, D("1.0"), 10) == first
    assert first.bar_ts == bars[-1].ts
    assert first.close == bars[-1].close
    assert first.side in (recipe.LONG, recipe.SHORT)
    # 49 bars is one short of five periods of ten: no signal, not a guess.
    short = BarSeries(bars=bars[:49], bar_ts=bars[48].ts, fresh=True)
    assert ut_signal(short, D("1.0"), 10) is None
    enough = BarSeries(bars=bars[:50], bar_ts=bars[49].ts, fresh=True)
    assert ut_signal(enough, D("1.0"), 10) is not None


def test_the_live_recipe_needs_seventy_bars():
    """ATR 14 times five. One bar fewer is insufficient history."""
    bars = tuple(synthetic_bars(70, 9))
    assert ut_signal(BarSeries(bars, bars[-1].ts, True), recipe.KV, recipe.ATR_PERIOD) is not None
    assert ut_signal(BarSeries(bars[:69], bars[68].ts, True), recipe.KV, recipe.ATR_PERIOD) is None


def test_a_signal_carries_the_closed_bar_before_it():
    bars = tuple(synthetic_bars(120, 5))
    points = ut_bot(bars, D("1.0"), 10)
    signal = ut_signal(BarSeries(bars, bars[-1].ts, True), D("1.0"), 10)
    assert signal is not None
    assert signal.prev_side == points[-2].side
    assert signal.prev_stop == points[-2].stop


# --- the 4h EMA trend ------------------------------------------------------


def bars_4h(closes: list[str]) -> list[Candle]:
    return [Candle(i * FOUR_HOUR_MS, D(c), D(c), D(c), D(c)) for i, c in enumerate(closes)]


def test_ema_is_seeded_with_the_first_value():
    # alpha = 2 / (3 + 1) = 0.5: 10 -> 0.5*20 + 0.5*10 = 15 -> 0.5*30 + 0.5*15 = 22.5
    assert ema([D(10), D(20), D(30)], 3) == [D(10), D(15), D("22.5")]
    assert ema([], 3) == []
    assert ema([D(7)] * 5, 20) == [D(7)] * 5
    with pytest.raises(ValueError, match="period"):
        ema([D(1)], 0)


def test_ema_matches_an_independent_float_recursion():
    values = [D(100 + (i * 37 % 11) - i // 3) for i in range(120)]
    for period in (20, 50):
        alpha = 2.0 / (period + 1)
        acc = float(values[0])
        for value in values[1:]:
            acc = alpha * float(value) + (1 - alpha) * acc
        assert float(ema(values, period)[-1]) == pytest.approx(acc, rel=1e-12)


def trend(closes: list[str], now: int, *, fast: int = 2, slow: int = 4, min_bars: int = 8):
    return trend_side(bars_4h(closes), now, fast=fast, slow=slow, min_bars=min_bars)


def test_the_trend_follows_the_fast_average_relative_to_the_slow_one():
    rising = [str(100 + i) for i in range(12)]
    falling = [str(100 - i) for i in range(12)]
    now = 12 * FOUR_HOUR_MS + 15_000
    assert trend(rising, now) == recipe.LONG
    assert trend(falling, now) == recipe.SHORT
    assert trend(["100"] * 12, now) is None, "equal averages are no trend"


def test_the_trend_uses_closed_4h_bars_only():
    closes = [str(100 + i) for i in range(12)]
    forming_crash = [*closes, "1"]  # the 13th bar is still forming at `now`
    now = 12 * FOUR_HOUR_MS + 3 * CHECK_MS
    assert trend(forming_crash, now) == recipe.LONG
    assert trend(forming_crash, 13 * FOUR_HOUR_MS + 15_000) == recipe.SHORT  # once it has closed


def test_the_trend_is_unknown_without_enough_or_current_history():
    closes = [str(100 + i) for i in range(12)]
    now = 12 * FOUR_HOUR_MS + 15_000
    assert trend(closes[:7], 7 * FOUR_HOUR_MS + 15_000) is None  # fewer than min_bars
    assert trend(closes[:11], now) is None  # the bar that closed last is missing
    assert trend([], now) is None
    shifted = [Candle(c.ts + CHECK_MS, c.open, c.high, c.low, c.close) for c in bars_4h(closes)]
    assert trend_side(shifted, now + CHECK_MS, fast=2, slow=4, min_bars=8) is None  # misaligned

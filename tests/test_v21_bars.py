"""v2.1 signal bars: UTC buckets, and a forming bar built from closed 15m candles.

Ported with ``bot/core/v21/bars.py`` from the bar-building tests of
runeclaw-bitget-bot (``tests/test_indicators.py`` at ``93d6c5dd``) and moved
onto the live recipe's bar sizes. Crypto reads 4h bars and adds the bar that is
still forming, built from the 15m candles that have closed; non-crypto reads
closed 120m bars only. The closed bars of both come from 1h candles.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from bot.core.v21 import recipe
from bot.core.v21.bars import (
    BarSeries,
    Candle,
    aggregate_bars,
    build_bars,
    candles_from_rows,
    current_bar_ts,
    last_closed_check,
)

D = Decimal
CHECK_MS = recipe.CHECK_MS
HOUR_MS = recipe.HOUR_MS
MINUTE_MS = recipe.MINUTE_MS
BAR_240 = 240 * MINUTE_MS
BAR_120 = 120 * MINUTE_MS
BAR_90 = 90 * MINUTE_MS


def candle(ts: int, o: str, h: str, low: str, c: str) -> Candle:
    return Candle(ts, D(o), D(h), D(low), D(c))


def history(count: int, step_ms: int) -> list[Candle]:
    """``count`` flat candles of ``step_ms`` starting at the epoch."""
    return [candle(i * step_ms, "100", "101", "99", "100") for i in range(count)]


def intrabar(hist: list[Candle], quarter: list[Candle], now: int) -> BarSeries:
    return build_bars(hist, quarter, now, bar_ms=BAR_240, history_ms=HOUR_MS,
                      evaluation=recipe.INTRABAR)


def bar_close(hist: list[Candle], quarter: list[Candle], now: int) -> BarSeries:
    return build_bars(hist, quarter, now, bar_ms=BAR_120, history_ms=HOUR_MS,
                      evaluation=recipe.BAR_CLOSE)


def test_the_last_closed_15m_candle_is_the_one_before_the_one_now_open():
    quarter_past = 7 * CHECK_MS
    assert last_closed_check(quarter_past) == 6 * CHECK_MS
    assert last_closed_check(quarter_past + 15_000) == 6 * CHECK_MS
    assert last_closed_check(quarter_past - 1) == 5 * CHECK_MS


@pytest.mark.parametrize(("bar_ms", "per_bar"), [(BAR_240, 16), (BAR_120, 8)])
def test_aggregate_builds_utc_aligned_bars_from_unordered_duplicated_input(bar_ms, per_bar):
    base = 16 * bar_ms
    quarters = [
        candle(base + i * CHECK_MS, str(100 + i), str(101 + i), str(99 + i), str(100.5 + i))
        for i in range(per_bar)
    ]
    shuffled = [quarters[3], quarters[0], *quarters, quarters[-1]]
    last = per_bar - 1
    assert aggregate_bars(shuffled, bar_ms) == [
        candle(base, "100", str(101 + last), "99", str(100.5 + last))
    ]
    two = aggregate_bars([*quarters, candle(base + bar_ms, "1", "2", "1", "2")], bar_ms)
    assert [b.ts for b in two] == [base, base + bar_ms]


def test_4h_and_2h_bars_are_aligned_to_the_utc_day():
    day = 86_400_000
    assert day % BAR_240 == 0
    assert day % BAR_120 == 0
    midnight = 19_700 * day
    assert current_bar_ts(midnight + 16 * MINUTE_MS, BAR_240) == midnight
    assert current_bar_ts(midnight + 256 * MINUTE_MS, BAR_240) == midnight + BAR_240
    # 15 seconds past midnight the newest closed candle still belongs to
    # yesterday's last bar.
    assert current_bar_ts(midnight + 15_000, BAR_240) == midnight - BAR_240


def test_the_forming_4h_bar_uses_only_closed_15m_candles():
    bar = 60 * BAR_240
    quarter = [
        candle(bar, "100", "103", "100", "102"),
        candle(bar + CHECK_MS, "102", "104", "101", "101.5"),
        candle(bar + 2 * CHECK_MS, "101.5", "999", "1", "500"),  # still open
    ]
    now = bar + 2 * CHECK_MS + 15_000
    # One 1h candle past the 60 closed bars: the hour the forming bar is in.
    series = intrabar(history(60 * 4 + 1, HOUR_MS), quarter, now)
    assert series.bar_ts == bar == current_bar_ts(now, BAR_240)
    assert series.fresh
    assert len(series.bars) == 61, "the forming bar's own 1h candle is not counted twice"
    assert series.bars[-1] == candle(bar, "100", "104", "100", "101.5")
    assert series.bars[-2] == candle(bar - BAR_240, "100", "101", "99", "100")


def test_a_wild_1h_candle_inside_the_forming_bar_is_not_read():
    """The forming bar is the 15m candles' alone. The venue's own forming 1h
    candle carries the price of the minute it was read, so a bar built from it
    would repaint between two reads of the same closed 15m candle."""
    bar = 60 * BAR_240
    hist = history(60 * 4, HOUR_MS)
    hist.append(candle(bar, "100", "999", "1", "500"))               # closed hour of the forming bar
    hist.append(candle(bar + HOUR_MS, "500", "999", "1", "700"))     # the hour still open
    quarter = [candle(bar + i * CHECK_MS, "100", "101", "99", "100") for i in range(5)]
    series = intrabar(hist, quarter, bar + 5 * CHECK_MS + 15_000)
    assert series.fresh
    assert series.bars[-1] == candle(bar, "100", "101", "99", "100")
    assert len(series.bars) == 61


def test_on_a_4h_boundary_the_current_bar_is_the_one_that_just_closed():
    bar = 60 * BAR_240
    quarter = [candle(bar + i * CHECK_MS, "100", "101", "99", "100") for i in range(16)]
    quarter.append(candle(bar + BAR_240, "100", "100", "100", "100"))  # new bar, still open
    series = intrabar(history(61 * 4, HOUR_MS), quarter, bar + BAR_240 + 15_000)
    assert series.bar_ts == bar
    assert series.fresh
    assert len(series.bars) == 61  # 60 closed from 1h data + the completed current bar


def test_a_missing_newest_15m_candle_is_stale_not_a_reading():
    bar = 60 * BAR_240
    quarter = [candle(bar, "100", "101", "99", "100")]
    hist = history(60 * 4, HOUR_MS)
    assert not intrabar(hist, quarter, bar + 3 * CHECK_MS + 15_000).fresh
    assert not intrabar(hist, [], bar + CHECK_MS + 15_000).fresh
    # And the other arm: with the newest closed candle present it is fresh.
    assert intrabar(hist, quarter, bar + CHECK_MS + 15_000).fresh


def test_a_leading_partial_bar_in_history_is_dropped():
    hist = history(60 * 4, HOUR_MS)[1:]  # starts one hour into a 4h bucket
    series = intrabar(hist, [], 60 * BAR_240 + CHECK_MS)
    assert series.bars[0].ts == BAR_240
    assert len(series.bars) == 59
    odd_hour = history(120, HOUR_MS)[1:]
    assert bar_close(odd_hour, [], 60 * BAR_120 + 15_000).bars[0].ts == BAR_120


def test_bar_close_ignores_the_bar_that_is_still_forming():
    bar = 60 * BAR_120  # the bar that is forming
    hist = history(60 * 2, HOUR_MS)
    hist.append(candle(bar, "100", "999", "1", "500"))  # forming 1h candle
    wild = [candle(bar + i * CHECK_MS, "100", "999", "1", "500") for i in range(4)]
    for minutes in (0, 15, 60, 105):
        series = bar_close(hist, wild, bar + minutes * MINUTE_MS + 15_000)
        assert series.fresh
        assert series.bar_ts == bar - BAR_120  # the last closed bar, all the way through
        assert len(series.bars) == 60
        assert series.bars[-1] == candle(bar - BAR_120, "100", "101", "99", "100")
    after = bar_close(
        [*hist, candle(bar + HOUR_MS, "500", "600", "400", "450")], wild,
        bar + BAR_120 + 15_000)
    assert after.bar_ts == bar
    assert after.bars[-1] == candle(bar, "100", "999", "1", "450")


def test_bar_close_is_stale_when_the_last_closed_bar_is_missing_or_incomplete():
    bar = 60 * BAR_120
    hist = history(60 * 2, HOUR_MS)
    assert not bar_close(hist[:-1], [], bar + 15_000).fresh  # second hour missing
    assert not bar_close(hist[:-2], [], bar + 15_000).fresh  # whole bar missing
    assert not bar_close([], [], bar + 15_000).fresh
    assert bar_close(hist, [], bar + 15_000).fresh


def test_bar_size_must_be_a_multiple_of_the_history_interval():
    with pytest.raises(ValueError, match="multiple"):
        build_bars([], [], 0, bar_ms=BAR_90, history_ms=HOUR_MS, evaluation=recipe.INTRABAR)


def test_exchange_rows_become_the_decimals_the_venue_printed():
    """ccxt hands prices over as floats. ``Decimal(0.1)`` is the binary
    expansion (0.1000000000000000055…); the venue printed ``0.1``, and the
    live strategy parses that string. The shortest repr is the same number."""
    rows = [[900_000, 0.1, 0.3, 0.1, 0.2, 12.5], [0, 97250.1, 97400.0, 97100.5, 97310.2, 3.0]]
    got = candles_from_rows(rows)
    assert got == [
        candle(0, "97250.1", "97400", "97100.5", "97310.2"),
        candle(900_000, "0.1", "0.3", "0.1", "0.2"),
    ], "sorted by open time, volume dropped, each price the printed decimal"


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), 0.0, -1.0, "abc", True])
def test_a_row_with_an_unreadable_price_is_refused_not_read_as_zero(bad):
    """A null close would otherwise become a bar at 0 and flip every signal
    short. The whole series is unreadable; the caller names the symbol unread."""
    rows = [[0, 100.0, 101.0, 99.0, 100.0, 1.0], [900_000, 100.0, 101.0, 99.0, bad, 1.0]]
    with pytest.raises(ValueError):
        candles_from_rows(rows)
    with pytest.raises(ValueError):
        candles_from_rows([[None, 100.0, 101.0, 99.0, 100.0, 1.0]])
    with pytest.raises(ValueError):
        candles_from_rows([[0, 100.0, 101.0]])

"""The 90m signal, rule by rule, on candles small enough to check by hand.

``tests/test_v21_90m_parity.py`` holds the port to the live checker on real
candles. This file pins each rule on its own, at its boundary, with a
companion on the other side of it:

* the windows: 400 closed 15m candles, 120 closed 4h candles, a candle still
  open never read;
* 90m buckets on the UTC grid, the leading partial bucket kept, a bucket
  closed only when it holds six candles and has ended;
* a hand vector whose ATR, trail, side and slope are worked out below;
* the chop gate: 0.15 passes, just under holds, no slope means no gate;
* the 4h trend: EMA20 >= EMA50 is long, under 55 bars is unread;
* the checker's state machine: a held flip leaves the side alone and is
  tried again, one flip per 90m bar;
* the 30 minute entry window, on its last millisecond and the one after;
* the recipe text, built from the constants it describes.
"""
from __future__ import annotations

import json
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from bot.core.v21 import recipe as v21_recipe
from bot.core.v21.bars import Candle
from bot.core.v21.indicators import DECIMAL_CONTEXT
from bot.core.v21_90m import recipe
from bot.core.v21_90m.bars import ninety_bars, quarter_window, trend_window
from bot.core.v21_90m.signal import (
    PENDING_CHOP_GATE,
    PENDING_NEXT_BAR,
    STATE_FRESH,
    STATE_HELD,
    STATE_STALE,
    STATE_WAITS,
    Step,
    Unreadable,
    chop_slope,
    entry_window_state,
    flip_first_seen,
    gate_holds,
    read_check,
    replay_strategy,
    trend_bias,
    trend_multiplier,
    walk_checks,
)
from tests.test_v21_signal_rules import STALE_TP
from tests.v21_90m_candles import (
    BAR,
    H4,
    HAND_NOW,
    T0,
    Q,
    candle,
    climb_then_drop,
    flat_quarters,
    flat_trend,
    hand_quarters,
    rising_trend,
)

D = Decimal
LONG, SHORT = recipe.LONG, recipe.SHORT


# --- the hand vector (worked out in tests/v21_90m_candles.py) ---------------


def test_the_hand_vector_reads_as_worked_out():
    reading = read_check(hand_quarters(), HAND_NOW)
    with localcontext(DECIMAL_CONTEXT):
        atr = (D(2) * 13 + D(11)) / 14
        trail = D(91) + recipe.KV * atr
    assert reading.bars == 21
    assert reading.bar_ts == T0 + 20 * BAR
    assert reading.bar_closed is False
    assert reading.close == D(91)
    assert reading.atr == atr
    assert reading.trail == trail
    assert reading.side == SHORT
    assert reading.slope == D(0)
    assert reading.gate_holds is True
    assert flip_first_seen(reading, HAND_NOW) == HAND_NOW


def test_one_candle_earlier_the_hand_vector_is_still_long():
    """The companion: before the drop, the forming bar is flat and the side long."""
    now = T0 + 20 * BAR + Q
    reading = read_check(hand_quarters()[:-1], now)
    assert reading.side == LONG
    assert reading.trail == D(98)
    # Long on the closed bars too, so it was first seen when the last bar closed.
    assert flip_first_seen(reading, now) == T0 + 20 * BAR


def test_the_hand_vector_trend_is_long_on_equal_averages_so_short_is_against_it():
    trend = trend_bias(flat_trend(60, HAND_NOW), HAND_NOW)
    assert trend == LONG
    assert trend_multiplier(SHORT, trend) == recipe.TREND_MULT_AGAINST
    assert trend_multiplier(LONG, trend) == recipe.TREND_MULT_WITH


# --- windows ----------------------------------------------------------------


def test_the_quarter_window_is_the_last_400_closed_candles():
    candles = flat_quarters(450)
    now = T0 + 430 * Q + Q // 2          # candle 430 is still open
    window = quarter_window(candles, now)
    assert len(window) == recipe.WINDOW_QUARTERS == 400
    assert window[-1].ts == T0 + 429 * Q
    assert window[0].ts == T0 + 30 * Q
    assert all(c.ts + Q <= now for c in window)


def test_a_candle_closes_on_its_last_millisecond_and_not_before():
    candles = flat_quarters(10)
    closing = T0 + 10 * Q                # candle 9 ends here
    assert quarter_window(candles, closing)[-1].ts == T0 + 9 * Q
    assert quarter_window(candles, closing - 1)[-1].ts == T0 + 8 * Q


def test_the_trend_window_is_the_last_120_closed_4h_candles():
    now = T0 + 200 * H4 + H4 // 2
    candles = [candle(T0 + i * H4, 100, 101, 99, 100) for i in range(201)]
    window = trend_window(candles, now)
    assert len(window) == recipe.TREND_BARS == 120
    assert window[-1].ts == T0 + 199 * H4   # candle 200 is still open
    assert all(c.ts + H4 <= now for c in window)


# --- 90m buckets ------------------------------------------------------------


def test_buckets_sit_on_the_utc_90m_grid_and_the_leading_partial_one_is_kept():
    start = T0 + 2 * Q                   # the window starts inside a bucket
    quarters = [candle(start + i * Q, 100, 101, 99, 100) for i in range(4 + 12)]
    now = start + 16 * Q
    series = ninety_bars(quarters, now)
    assert [b.ts for b in series.bars] == [T0, T0 + BAR, T0 + 2 * BAR]
    assert all(b.ts % BAR == 0 for b in series.bars)
    # 4 candles, 6, 6: the partial lead is kept and is not a closed bar.
    assert series.closed == (False, True, True)


def test_a_bucket_is_closed_only_with_six_candles_once_it_has_ended():
    quarters = flat_quarters(6)
    assert ninety_bars(quarters, T0 + BAR).closed == (True,)
    assert ninety_bars(quarters[:5], T0 + BAR).closed == (False,)   # a gap
    assert ninety_bars(quarters, T0 + BAR - 1).closed == (False,)   # not ended


def test_a_bar_merges_its_candles_open_high_low_close():
    quarters = [
        candle(T0, 10, 12, 9, 11),
        candle(T0 + Q, 11, 15, 10, 14),
        candle(T0 + 2 * Q, 14, 14, 7, 8),
    ]
    bar = ninety_bars(quarters, T0 + 3 * Q).bars[0]
    assert (bar.open, bar.high, bar.low, bar.close) == (D(10), D(15), D(7), D(8))


# --- the chop gate ----------------------------------------------------------


def test_the_gate_holds_strictly_below_its_threshold():
    assert gate_holds(recipe.SLOPE_GATE) is False
    assert gate_holds(recipe.SLOPE_GATE - D("0.0001")) is True
    assert gate_holds(recipe.SLOPE_GATE + D("0.0001")) is False
    assert gate_holds(D(0)) is True


def test_no_slope_means_no_gate():
    assert gate_holds(None) is False


def test_the_slope_is_read_on_closed_bars_only():
    """The forming bar of the hand vector moves the price a lot; the slope does
    not see it."""
    series = ninety_bars(hand_quarters(), HAND_NOW)
    assert series.closed[-1] is False
    assert chop_slope(series) == D(0)


def test_the_slope_is_none_with_too_few_closed_bars():
    quarters = flat_quarters(13 * 6)     # 13 closed bars, one short of the ATR
    assert chop_slope(ninety_bars(quarters, T0 + 13 * BAR)) is None
    quarters = flat_quarters(14 * 6)
    assert chop_slope(ninety_bars(quarters, T0 + 14 * BAR)) == D(0)


def test_the_slope_is_the_ema_move_over_three_closed_bars_in_atr():
    """A steady climb: each bar closes one higher, high and low one either side."""
    quarters = []
    for bar in range(30):
        for k in range(6):
            close = 100 + bar
            quarters.append(candle(T0 + bar * BAR + k * Q, close, close + 1, close - 1, close))
    series = ninety_bars(quarters, T0 + 30 * BAR)
    slope = chop_slope(series)
    assert slope is not None and slope > recipe.SLOPE_GATE
    assert gate_holds(slope) is False


# --- the 4h trend -----------------------------------------------------------


def test_the_trend_follows_the_two_averages():
    now = T0 + 100 * H4
    assert trend_bias(rising_trend(120, now, 5), now) == LONG
    assert trend_bias(rising_trend(120, now, -5), now) == SHORT


def test_the_trend_needs_55_closed_bars():
    now = T0 + 100 * H4
    assert trend_bias(rising_trend(55, now, 5), now) == LONG
    assert trend_bias(rising_trend(54, now, 5), now) is None


def test_a_trend_whose_newest_closed_bar_is_missing_is_not_read():
    now = T0 + 100 * H4
    candles = rising_trend(120, now, 5)
    assert trend_bias(candles[:-1], now) is None


def test_an_unread_trend_has_no_multiplier():
    assert trend_multiplier(LONG, None) is None
    assert trend_multiplier(SHORT, None) is None


# --- the reading refuses what it cannot read --------------------------------


def test_too_few_bars_is_unread_not_a_side():
    quarters = flat_quarters(recipe.MIN_SIGNAL_BARS * 6)
    with pytest.raises(Unreadable) as raised:
        read_check(quarters, T0 + recipe.MIN_SIGNAL_BARS * BAR)
    assert raised.value.reason == "insufficient_history"
    # One more bar and it reads: a flip needs the closed bars to read on their own.
    quarters = flat_quarters((recipe.MIN_SIGNAL_BARS + 1) * 6)
    assert read_check(quarters, T0 + (recipe.MIN_SIGNAL_BARS + 1) * BAR).side in (LONG, SHORT)


def test_a_market_that_never_moved_is_unread_not_short():
    """The checker calls a zero ATR short (the close is not above the trail);
    nothing moved, so this view says so instead of naming a side."""
    quarters = [candle(T0 + i * Q, 100, 100, 100, 100) for i in range(150)]
    with pytest.raises(Unreadable) as raised:
        read_check(quarters, T0 + 150 * Q)
    assert raised.value.reason == "no_signal"


# --- the state machine ------------------------------------------------------


def steps(*rows) -> list[Step]:
    """``(side, bar, gate_holds)`` per 15m check, the bar as an index."""
    return [Step(at_ms=T0 + i * Q, side=s, bar_ts=T0 + b * BAR, gate_holds=g)
            for i, (s, b, g) in enumerate(rows)]


def test_the_seed_stands_until_the_side_changes():
    walk = walk_checks(steps((LONG, 0, False), (LONG, 0, False), (LONG, 1, True)))
    assert (walk.side, walk.flip_index, walk.pending) == (LONG, None, None)


def test_a_change_with_the_gate_open_is_a_flip():
    walk = walk_checks(steps((LONG, 0, False), (SHORT, 0, False)))
    assert (walk.side, walk.flip_index, walk.pending) == (SHORT, 1, None)


def test_a_held_change_leaves_the_side_alone_and_is_tried_again():
    walk = walk_checks(steps((LONG, 0, False), (SHORT, 0, True)))
    assert (walk.side, walk.flip_index, walk.pending) == (LONG, None, PENDING_CHOP_GATE)
    walk = walk_checks(steps((LONG, 0, False), (SHORT, 0, True), (SHORT, 0, False)))
    assert (walk.side, walk.flip_index, walk.pending) == (SHORT, 2, None)


def test_a_held_change_that_reverts_leaves_nothing_pending():
    walk = walk_checks(steps((LONG, 0, False), (SHORT, 0, True), (LONG, 0, True)))
    assert (walk.side, walk.flip_index, walk.pending) == (LONG, None, None)


def test_one_flip_per_bar():
    rows = [(LONG, 0, False), (SHORT, 1, False), (LONG, 1, False)]
    walk = walk_checks(steps(*rows))
    assert (walk.side, walk.flip_index, walk.pending) == (SHORT, 1, PENDING_NEXT_BAR)
    walk = walk_checks(steps(*rows, (LONG, 2, False)))
    assert (walk.side, walk.flip_index, walk.pending) == (LONG, 3, None)


def test_the_bar_rule_comes_before_the_gate():
    """The checker skips a same-bar change before it asks the gate."""
    walk = walk_checks(steps((LONG, 0, False), (SHORT, 1, False), (LONG, 1, True)))
    assert walk.pending == PENDING_NEXT_BAR


def test_an_empty_walk_is_refused():
    with pytest.raises(ValueError):
        walk_checks([])


# --- the entry window -------------------------------------------------------


def test_a_flip_is_an_entry_for_30_minutes_and_not_one_millisecond_more():
    seen = T0 + 7 * Q
    until = seen + recipe.STALE_FLIP_MAX_AGE_MINUTES * recipe.MINUTE_MS
    assert entry_window_state(seen, seen) == STATE_FRESH
    assert entry_window_state(seen, until) == STATE_FRESH
    assert entry_window_state(seen, until + 1) == STATE_STALE


def test_a_side_with_no_known_flip_is_not_an_entry():
    assert entry_window_state(None, T0) == STATE_STALE


# --- the replay, on candles -------------------------------------------------


def first_short_check() -> int:
    """The first 15m close at which the climb-then-drop series reads short."""
    for k in range(1, 12):
        now = T0 + (30 * 6 + k) * Q
        if read_check(climb_then_drop(k), now).side == SHORT:
            return now
    raise AssertionError("the drop never turned the side")


def test_a_flip_inside_the_replay_is_fresh_from_its_first_close():
    now = first_short_check()
    k = (now - T0) // Q - 30 * 6
    replay = replay_strategy(climb_then_drop(k), now)
    assert replay.reading.side == SHORT
    assert replay.side == SHORT
    assert replay.pending is None
    assert replay.first_seen_ms == now
    assert replay.state == STATE_FRESH
    assert replay.fresh_until_ms == now + recipe.STALE_FLIP_MAX_AGE_MINUTES * recipe.MINUTE_MS


def test_the_same_flip_two_closes_later_is_fresh_and_three_closes_later_stale():
    flip = first_short_check()
    k = (flip - T0) // Q - 30 * 6
    later = replay_strategy(climb_then_drop(k + 2), flip + 2 * Q)
    assert (later.side, later.first_seen_ms, later.state) == (SHORT, flip, STATE_FRESH)
    later = replay_strategy(climb_then_drop(k + 3), flip + 3 * Q)
    assert (later.side, later.first_seen_ms, later.state) == (SHORT, flip, STATE_STALE)


def test_a_side_older_than_the_replay_is_stale_with_its_floor():
    quarters = climb_then_drop(0)
    now = T0 + 30 * 6 * Q
    replay = replay_strategy(quarters, now)
    assert replay.side == LONG
    assert replay.first_seen_ms is None
    assert replay.state == STATE_STALE
    assert replay.since_ms == now - recipe.REPLAY_CHECKS * Q


def test_a_flip_the_gate_holds_is_held_and_the_side_stays():
    replay = replay_strategy(hand_quarters(), HAND_NOW)
    assert replay.reading.side == SHORT
    assert replay.side == LONG
    assert replay.pending == PENDING_CHOP_GATE
    assert replay.state == STATE_HELD
    assert replay.fresh_until_ms is None


def test_the_drop_turns_the_side_on_its_first_candle():
    """The climb's bars span about 8; one candle 40 down crosses the trail."""
    assert first_short_check() == T0 + 181 * Q


def test_a_second_change_inside_the_flip_bar_waits():
    """Climb, drop to short on the first candle of bar 30, then rebound 200
    on its second: long again on the UT Bot, inside the bar the strategy just
    flipped on, so the strategy stays short and waits for the next bar."""
    quarters = climb_then_drop(1)
    close = quarters[-1].close
    quarters.append(Candle(T0 + 181 * Q, close, close + 200, close, close + 200))
    now = T0 + 182 * Q
    replay = replay_strategy(quarters, now)
    assert replay.reading.side == LONG
    assert replay.reading.bar_ts == T0 + 30 * BAR
    assert replay.side == SHORT
    assert replay.pending == PENDING_NEXT_BAR
    assert replay.state == STATE_WAITS
    assert replay.first_seen_ms == T0 + 181 * Q      # the short it flipped to
    assert replay.fresh_until_ms is None             # waiting is not an entry


# --- the recipe -------------------------------------------------------------


def test_the_pairs_are_the_4h_packages_crypto_pairs_and_the_specs():
    spec = json.loads((Path(__file__).parent / "fixtures" / "v21_90m" / "recipe-90m.json")
                      .read_text(encoding="utf-8"))
    assert recipe.SYMBOLS is v21_recipe.CRYPTO_SYMBOLS
    assert len(recipe.SYMBOLS) == 18
    assert set(recipe.SYMBOLS) == set(spec["symbols_crypto_18"])


def test_the_recipe_matches_the_spec():
    spec = json.loads((Path(__file__).parent / "fixtures" / "v21_90m" / "recipe-90m.json")
                      .read_text(encoding="utf-8"))
    assert D(str(spec["signal"]["kv"])) == recipe.KV
    assert spec["signal"]["atr_period"] == recipe.ATR_PERIOD
    assert spec["signal"]["min_bars"] == recipe.MIN_SIGNAL_BARS
    assert spec["trend_filter"]["fast_ema"] == recipe.TREND_EMA_FAST
    assert spec["trend_filter"]["slow_ema"] == recipe.TREND_EMA_SLOW
    assert spec["trend_filter"]["min_bars"] == recipe.TREND_MIN_BARS
    assert D(str(spec["trend_filter"]["multiplier_with"])) == recipe.TREND_MULT_WITH
    assert D(str(spec["trend_filter"]["multiplier_against"])) == recipe.TREND_MULT_AGAINST
    assert D(str(spec["chop_gate"]["threshold"])) == recipe.SLOPE_GATE
    assert spec["chop_gate"]["ema_len"] == recipe.SLOPE_EMA_LEN
    assert spec["chop_gate"]["lookback_bars"] == recipe.SLOPE_LOOKBACK
    assert spec["stale_rule_minutes"] == recipe.STALE_FLIP_MAX_AGE_MINUTES
    assert spec["one_flip_per_signal_bar"] is True


def test_the_live_date_is_13_december_0727_utc():
    assert recipe.LIVE_SINCE_MS == 1797146820000
    assert recipe.live_since_text() == "13 Dec 2026, 08:27 CET"


def test_the_r_multiples_come_from_the_atr_multiples():
    labels = recipe.describe_recipe()["labels"]
    assert labels["stop_r"] == "−1.0R"
    assert labels["tp1_r"] == "+2.00R"
    assert labels["tp_percent"] == "50"


def test_the_recipe_says_the_take_profit_live_places():
    """Live's rule export of 30 Dec 2026: a post-only limit take-profit for
    50% of the position at 6 ATR, for the full position only when half is
    below the minimum. The recipe said 5 ATR (+1.67R) until then."""
    facts = recipe.describe_recipe()
    assert recipe.TP_ATR_MULT == D("6") and recipe.TP_FRACTION == D("0.5")
    assert (facts["tp_atr_mult"], facts["tp_r"]) == ("6", "2.0000")
    assert facts["labels"]["tp_atr"] == "6"
    said = [line for line in facts["lines"] if "ake-profit" in line]
    assert said == [
        "Stop 3 ATR from the entry (−1.0R). Take-profit: a post-only limit for 50% of the "
        "position at 6 ATR (+2.00R), or for the full position if half is below the minimum; "
        "the rest closes on the next flip."]
    text = "\n".join(facts["lines"])
    assert STALE_TP.search(text) is None, STALE_TP.search(text)
    assert "0.15 ATR" in text, "the gate's own figure ends in 5 and is not the take-profit"
    assert "1.67" not in text


def test_the_recipe_text_is_built_from_the_constants(monkeypatch):
    before = recipe.describe_recipe()
    text = "\n".join(before["lines"])
    for needle in ("kv 1.0", "ATR 14", "400 closed 15m", "EMA20 against EMA50", "120",
                   "0.15", "One flip per 90m bar", "3 ATR", "6 ATR", "50%", "30 minutes", "18"):
        assert needle in text, needle
    monkeypatch.setattr(recipe, "SLOPE_GATE", D("0.2"))
    monkeypatch.setattr(recipe, "STALE_FLIP_MAX_AGE_MINUTES", 45)
    after = recipe.describe_recipe()
    joined = "\n".join(after["lines"])
    assert "0.2 ATR" in joined and "0.15" not in joined
    assert "45 minutes" in joined
    assert after["labels"]["gate"] == "0.2"

"""The 90m snapshot: one row per pair, facts only, no price, no order.

What the Telegram text, the card and the website are drawn from. A read row
says what the UT Bot reads now, the side the strategy stands on, and why the
two differ when they do. An unread row says why and carries no side. No row
carries a price, a size, a margin or a leverage; the chart is in R units
around the latest close, so it shows the shape and the levels and no price.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from bot.core.v21.bars import Candle
from bot.core.v21_90m import recipe
from bot.core.v21_90m.signal import (
    PENDING_CHOP_GATE,
    REASON_INSUFFICIENT_HISTORY,
    STATE_FRESH,
    STATE_HELD,
    STATE_STALE,
    read_check,
)
from bot.core.v21_90m.snapshot import (
    READ_ROW_KEYS,
    REASON_NOT_READ,
    REASON_STALE_DATA,
    SNAPSHOT_KEYS,
    UNREAD_ROW_KEYS,
    assemble_snapshot,
    missing_row,
    row_state_at,
    snapshot_current_at,
    snapshot_row,
)
from tests.v21_90m_candles import (
    BAR,
    HAND_NOW,
    T0,
    Q,
    candle,
    climb_then_drop,
    flat_quarters,
    flat_trend,
    hand_quarters,
)

D = Decimal
BTC = "BTCUSDT"
#: The record the stats reader gives with no file: pending, no numbers.
PENDING = {"status": "pending", "reason": None, "as_of_ms": None, "sleeve": None,
           "differences": [], "windows": [], "shown": []}
#: Keys that would carry a price or an account's position. None may appear
#: anywhere in a snapshot, at any depth.
FORBIDDEN_KEYS = frozenset({
    "close", "open", "high", "low", "price", "atr", "trail", "ut_trail", "stop",
    "stop_ref", "take_profit", "take_profit_ref", "entry", "entry_price", "mark",
    "size", "size_usd", "margin", "leverage", "notional", "qty", "quantity",
    "amount", "pnl", "equity", "balance", "position",
})


def all_keys(value) -> set[str]:
    out: set[str] = set()
    if isinstance(value, dict):
        for key, inner in value.items():
            out.add(key)
            out |= all_keys(inner)
    elif isinstance(value, list):
        for inner in value:
            out |= all_keys(inner)
    return out


def hand_row():
    return snapshot_row(BTC, quarters=hand_quarters(), trend_candles=flat_trend(60, HAND_NOW),
                        now_ms=HAND_NOW)


def test_a_read_row_says_what_the_ut_bot_reads_and_what_the_strategy_stands_on():
    row, chart = hand_row()
    assert tuple(row) == READ_ROW_KEYS
    assert row["state"] == "read"
    assert row["symbol"] == BTC and row["base"] == "BTC"
    assert row["ut_side"] == recipe.SHORT
    assert row["side"] == recipe.LONG
    assert row["signal_state"] == STATE_HELD
    assert row["pending"] == PENDING_CHOP_GATE
    assert row["bar_ts"] == T0 + 20 * BAR
    assert row["bar_closed"] is False
    assert row["trend"] == recipe.LONG
    # Every field of the row describes the side it shows: long, with a long
    # trend. Not the held short's 0.5, which a card would print beside LONG.
    assert row["trend_multiplier"] == "1.0"
    assert row["slope"] == "0.0000"
    assert row["gate_holds"] is True
    assert row["fresh_until_ms"] is None
    assert chart is not None


def test_a_fresh_row_carries_its_window():
    now = T0 + 181 * Q
    row, _ = snapshot_row(BTC, quarters=climb_then_drop(1), trend_candles=flat_trend(60, now),
                          now_ms=now)
    assert row["signal_state"] == STATE_FRESH
    assert row["side"] == row["ut_side"] == recipe.SHORT
    assert row["flip_at_ms"] == now and row["first_seen_ms"] == now
    assert row["fresh_until_ms"] == now + 30 * recipe.MINUTE_MS
    assert row["pending"] is None
    assert row["gate_holds"] is False


def test_a_row_whose_side_predates_the_replay_says_since_when():
    now = T0 + 180 * Q
    row, _ = snapshot_row(BTC, quarters=climb_then_drop(0), trend_candles=flat_trend(60, now),
                          now_ms=now)
    assert row["signal_state"] == STATE_STALE
    assert row["first_seen_ms"] is None and row["flip_at_ms"] is None
    assert row["since_ms"] == now - recipe.REPLAY_CHECKS * Q


def test_no_row_and_no_chart_carries_a_price_or_an_account():
    row, chart = hand_row()
    assert not all_keys(row) & FORBIDDEN_KEYS
    assert not all_keys(chart) & FORBIDDEN_KEYS


def test_the_chart_is_in_r_around_the_latest_close():
    """1R is the stop distance, three ATR. The latest close is zero; the flat
    bars at 100 sit (100 - 91) / (3 * 37/14) above it."""
    _, chart = hand_row()
    assert chart["unit"] == "R"
    bars = chart["bars_r"]
    assert len(bars) == 21                       # all the bars there are, up to 40 closed + 1
    ts, o, h, low, c = bars[-1]
    assert ts == T0 + 20 * BAR and c == "0.0000"
    reading = read_check(hand_quarters(), HAND_NOW)
    unit = recipe.STOP_ATR_MULT * reading.atr
    expected = ((D(100) - D(91)) / unit).quantize(D("0.0001"))
    assert bars[0][4] == str(expected)
    assert chart["closed"][-1] is False and all(chart["closed"][1:-1])
    assert len(chart["trail_r"]) == len(bars)
    assert chart["trail_r"][-1] == str(((reading.trail - D(91)) / unit).quantize(D("0.0001")))
    # Bars before the ATR has a value have no trail.
    assert chart["trail_r"][: recipe.ATR_PERIOD - 1] == [None] * (recipe.ATR_PERIOD - 1)


def test_the_chart_keeps_the_last_40_closed_bars_and_the_forming_one():
    quarters = flat_quarters(60 * 6) + [candle(T0 + 60 * BAR, 100, 102, 98, 101)]
    now = T0 + 60 * BAR + Q
    _, chart = snapshot_row(BTC, quarters=quarters, trend_candles=flat_trend(60, now), now_ms=now)
    assert len(chart["bars_r"]) == recipe.CHART_CLOSED_BARS + 1
    assert chart["bars_r"][-1][0] == T0 + 60 * BAR
    assert chart["bars_r"][0][0] == T0 + 20 * BAR


def test_the_slope_is_cut_not_rounded_so_a_held_slope_never_prints_at_the_gate():
    from bot.core.v21_90m.snapshot import _slope_text
    assert _slope_text(D("0.149999")) == "0.1499"
    assert _slope_text(D("0.15")) == "0.1500"
    assert _slope_text(D("2.5")) == "2.5000"
    assert _slope_text(None) is None


def test_a_row_whose_newest_candle_is_missing_is_stale_data_not_a_side():
    quarters = hand_quarters()
    row, chart = snapshot_row(BTC, quarters=quarters[:-1], trend_candles=flat_trend(60, HAND_NOW),
                              now_ms=HAND_NOW)
    assert row == missing_row(BTC, REASON_STALE_DATA)
    assert chart is None
    assert "side" not in row and "ut_side" not in row


def test_too_little_history_is_unread():
    quarters = flat_quarters(10 * 6)
    now = T0 + 10 * BAR
    row, chart = snapshot_row(BTC, quarters=quarters, trend_candles=flat_trend(60, now), now_ms=now)
    assert row["state"] == "unread" and row["reason"] == REASON_INSUFFICIENT_HISTORY
    assert tuple(row) == UNREAD_ROW_KEYS and chart is None


def test_an_unread_trend_is_said_and_carries_no_multiplier():
    row, _ = snapshot_row(BTC, quarters=hand_quarters(), trend_candles=flat_trend(20, HAND_NOW),
                          now_ms=HAND_NOW)
    assert row["state"] == "read"
    assert row["trend"] is None and row["trend_multiplier"] is None


# --- the snapshot -----------------------------------------------------------


def test_every_pair_appears_once_in_the_recipes_order():
    row, chart = hand_row()
    snap = assemble_snapshot([row], {BTC: chart}, HAND_NOW, PENDING)
    assert tuple(snap) == SNAPSHOT_KEYS
    assert [r["symbol"] for r in snap["rows"]] == list(recipe.SYMBOLS)
    others = [r for r in snap["rows"] if r["symbol"] != BTC]
    assert all(r == missing_row(r["symbol"], REASON_NOT_READ) for r in others)
    assert snap["counts"] == {"symbols": 18, "read": 1, "unread": 17}
    assert set(snap["charts"]) == {BTC}
    assert snap["strategy"] == "v2.1 90m"
    assert snap["recipe"] == recipe.describe_recipe()


def test_one_unread_pair_does_not_blank_the_board():
    row, chart = hand_row()
    rows = [row, missing_row("ETHUSDT", "read_failed", "TimeoutError")]
    snap = assemble_snapshot(rows, {BTC: chart}, HAND_NOW, PENDING)
    by = {r["symbol"]: r for r in snap["rows"]}
    assert by[BTC]["state"] == "read"
    assert by["ETHUSDT"]["reason"] == "read_failed" and by["ETHUSDT"]["detail"] == "TimeoutError"


def test_the_snapshot_refuses_a_row_it_does_not_publish():
    row, chart = hand_row()
    with pytest.raises(ValueError):
        assemble_snapshot([{**row, "close": "91"}], {}, HAND_NOW, PENDING)
    with pytest.raises(ValueError):
        assemble_snapshot([{**row, "symbol": "XAUUSDT"}], {}, HAND_NOW, PENDING)
    with pytest.raises(ValueError):
        assemble_snapshot([row, row], {}, HAND_NOW, PENDING)
    with pytest.raises(ValueError):
        assemble_snapshot([row], {"ETHUSDT": chart}, HAND_NOW, PENDING)   # a chart with no read row
    with pytest.raises(ValueError):
        assemble_snapshot([{**row, "signal_state": "open"}], {}, HAND_NOW, PENDING)
    with pytest.raises(ValueError):
        assemble_snapshot([row], {}, HAND_NOW, {**PENDING, "equity": "1000"})


def test_a_snapshot_is_current_through_the_next_close_and_five_minutes():
    snap = assemble_snapshot([], {}, HAND_NOW, PENDING)
    assert snap["as_of_ms"] == HAND_NOW
    assert snap["fresh_until_ms"] == HAND_NOW + Q + 5 * recipe.MINUTE_MS
    assert snapshot_current_at(snap, snap["fresh_until_ms"]) is True
    assert snapshot_current_at(snap, snap["fresh_until_ms"] + 1) is False
    assert snapshot_current_at({"fresh_until_ms": "soon"}, HAND_NOW) is False


def test_a_fresh_row_is_stale_to_a_reader_after_its_window():
    now = T0 + 181 * Q
    row, _ = snapshot_row(BTC, quarters=climb_then_drop(1), trend_candles=flat_trend(60, now),
                          now_ms=now)
    assert row_state_at(row, row["fresh_until_ms"]) == STATE_FRESH
    assert row_state_at(row, row["fresh_until_ms"] + 1) == STATE_STALE


def test_a_held_row_stays_held_and_an_unread_row_has_no_state():
    row, _ = hand_row()
    assert row_state_at(row, HAND_NOW + 10 * Q) == STATE_HELD
    assert row_state_at(missing_row(BTC, REASON_NOT_READ), HAND_NOW) is None
    assert row_state_at({**row, "signal_state": "maybe"}, HAND_NOW) is None
    fresh_without_deadline = {**row, "signal_state": STATE_FRESH, "fresh_until_ms": None}
    assert row_state_at(fresh_without_deadline, HAND_NOW) is None


def test_the_candle_type_is_the_4h_packages():
    """One candle type, not two."""
    assert hand_quarters()[0].__class__ is Candle

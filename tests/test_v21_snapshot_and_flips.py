"""The v2.1 snapshot: what the Telegram bot and the website are handed.

One row per symbol of the recipe. A row that was read carries the signal as
facts (a side, prices, a ratio, times); a row that was not read carries a
reason and nothing else. There is no order on it: no size, no quantity, no
margin, no leverage, no order type. The window in which a flip is an entry is
on the row as a deadline, because the answer depends on the clock of whoever
reads it.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from bot.core.v21 import recipe
from bot.core.v21.bars import candles_from_rows
from bot.core.v21.signal import (
    CLOSE_ONLY_NON_CRYPTO,
    CLOSE_ONLY_STALE_FLIP,
    ENTRY_OPEN,
    ENTRY_OPEN_AGE_UNKNOWN,
    exit_levels,
)
from bot.core.v21.snapshot import (
    READ_ROW_KEYS,
    SNAPSHOT_KEYS,
    UNREAD_ROW_KEYS,
    build_snapshot,
    decimal_text,
    entry_state_at,
    read_row,
    unread_row,
)
from tests import v21_reference as ref
from tests.test_v21_signal_rules import CRASH, DRIFT, T_CRASH, T_UP, UPTREND, view_at

D = Decimal
MIN = recipe.MINUTE_MS

#: Fragments of a key that would make the snapshot an order, a balance or a
#: dollar figure. Matched against every key at every depth.
ORDER_WORDS = (
    "size", "qty", "quantity", "margin", "notional", "leverage", "order", "client",
    "oid", "reduce", "post_only", "balance", "equity", "pnl", "usd", "amount",
    "trigger", "contracts", "fee",
)


def row_at(symbol: str, closes: list[float], now: int) -> dict:
    served = ref.served(symbol, ref.expand(ref.path_rows(closes), now))
    c = {key: candles_from_rows(rows) for key, rows in served.items()}
    return read_row(symbol, history=c["1H"], quarter=c["15m"], trend_candles=c["4H"], now_ms=now)


def all_keys(node) -> list[str]:
    if isinstance(node, dict):
        return [*node, *(k for v in node.values() for k in all_keys(v))]
    if isinstance(node, list):
        return [k for v in node for k in all_keys(v)]
    return []


def test_a_read_row_is_the_signal_as_facts():
    now = T_CRASH + 15_000
    row = row_at("BTCUSDT", CRASH, now)
    view = view_at("BTCUSDT", CRASH, now)
    levels = exit_levels(recipe.SHORT, view.signal.close, view.signal.atr)
    assert tuple(row) == READ_ROW_KEYS
    assert row["symbol"] == "BTCUSDT"
    assert row["base"] == "BTC"
    assert row["tier"] == recipe.TIER_CRYPTO
    assert row["state"] == "read"
    assert row["side"] == recipe.SHORT
    assert row["prev_side"] == recipe.LONG
    assert row["bar_ts"] == view.bar_ts
    assert row["close"] == repr(CRASH[-1])
    assert row["atr"] == decimal_text(view.signal.atr)
    assert row["atr_pct"] == decimal_text(view.atr_pct)
    assert row["ut_trail"] == decimal_text(view.signal.stop)
    assert row["trend"] == recipe.LONG
    assert row["trend_multiplier"] == "0.5", "short against a rising 4h trend"
    assert row["stop_ref"] == decimal_text(levels.stop)
    assert row["take_profit_ref"] == decimal_text(levels.take_profit)
    assert D(row["stop_ref"]) > D(row["close"]) > D(row["take_profit_ref"]), "a short's levels"
    assert row["flip_first_close_ms"] == T_CRASH
    assert row["flip_age_floor"] is False
    assert row["entry_rule"] == "window"
    assert row["entry_open_until_ms"] == T_CRASH + 30 * MIN


def test_a_long_row_with_the_trend_carries_the_full_factor_and_levels_the_other_way():
    now = T_UP + 15_000
    row = row_at("BTCUSDT", UPTREND, now)
    assert (row["side"], row["trend"], row["trend_multiplier"]) == (recipe.LONG, recipe.LONG, "1.0")
    assert D(row["stop_ref"]) < D(row["close"]) < D(row["take_profit_ref"])
    atr, close = D(row["atr"]), D(row["close"])
    assert D(row["stop_ref"]) == pytest.approx(close - 3 * atr, rel=D("1e-9"))
    assert D(row["take_profit_ref"]) == pytest.approx(close + 5 * atr, rel=D("1e-9"))
    # The side has held for the whole lookback: the first close is a floor.
    assert row["flip_age_floor"] is True
    assert row["entry_open_until_ms"] == row["flip_first_close_ms"] + 30 * MIN


def test_a_non_crypto_row_says_close_only_and_carries_no_window():
    row = row_at("XAUUSDT", UPTREND, T_UP + 15_000)
    assert row["tier"] == recipe.TIER_NON_CRYPTO
    assert row["state"] == "read" and row["side"] == recipe.LONG
    assert row["entry_rule"] == "non_crypto_close_only"
    assert row["entry_open_until_ms"] is None
    assert row["flip_first_close_ms"] is None


def test_a_symbol_that_was_not_read_names_why_and_shows_no_side():
    now = T_UP + 15_000
    served = ref.served("BTCUSDT", ref.expand(ref.path_rows(UPTREND), now))
    c = {key: candles_from_rows(rows) for key, rows in served.items()}
    stale = read_row("BTCUSDT", history=c["1H"], quarter=c["15m"][:-1],
                     trend_candles=c["4H"], now_ms=now)
    short = read_row("BTCUSDT", history=c["1H"][-41:], quarter=c["15m"],
                     trend_candles=c["4H"], now_ms=now)
    failed = unread_row("BTCUSDT", "NetworkError")
    for row, reason in ((stale, "stale_data"), (short, "insufficient_history"),
                        (failed, "NetworkError")):
        assert tuple(row) == UNREAD_ROW_KEYS
        assert row == {"symbol": "BTCUSDT", "base": "BTC", "tier": recipe.TIER_CRYPTO,
                       "state": "unread", "reason": reason}
    with pytest.raises(KeyError):
        unread_row("DOGEUSDT", "NetworkError")


def test_a_flat_market_has_no_signal_and_is_not_called_short_history():
    """Enough current bars, and every one the same price: the ATR is zero and
    the UT Bot has no side. That is its own reason, not "insufficient"."""
    now = T_UP + 15_000
    flat = ref.path_rows([100.0] * len(UPTREND))
    served = ref.served("BTCUSDT", ref.expand(flat, now))
    c = {key: candles_from_rows(rows) for key, rows in served.items()}
    row = read_row("BTCUSDT", history=c["1H"], quarter=c["15m"], trend_candles=c["4H"],
                   now_ms=now)
    assert row == {"symbol": "BTCUSDT", "base": "BTC", "tier": recipe.TIER_CRYPTO,
                   "state": "unread", "reason": "no_signal"}


def test_no_key_on_the_snapshot_is_an_order_a_balance_or_a_dollar_figure():
    now = T_CRASH + 15_000
    snapshot = build_snapshot(
        [row_at("BTCUSDT", CRASH, now), row_at("XAUUSDT", CRASH, now),
         unread_row("ETHUSDT", "TimeoutError")], now)
    keys = all_keys(snapshot)
    assert "side" in keys and "take_profit_ref" in keys, "the walk reaches the rows"
    assert "tp_atr_mult" in keys, "and the recipe"
    for key in keys:
        assert not any(word in key.lower() for word in ORDER_WORDS), key
    for word in ORDER_WORDS:
        assert not any(word in key for key in (*READ_ROW_KEYS, *UNREAD_ROW_KEYS)), word


def test_numbers_cross_the_wire_as_text_and_the_whole_thing_is_json():
    now = T_CRASH + 15_000
    snapshot = build_snapshot([row_at("BTCUSDT", CRASH, now)], now)
    again = json.loads(json.dumps(snapshot))
    assert again == snapshot
    row = next(r for r in again["rows"] if r["symbol"] == "BTCUSDT")
    for key in ("close", "atr", "atr_pct", "ut_trail", "trend_multiplier", "stop_ref",
                "take_profit_ref"):
        assert isinstance(row[key], str), key
        assert D(row[key]) > 0, key
        assert "E" not in row[key].upper(), "no exponent on the wire"
    for key in ("bar_ts", "flip_first_close_ms", "entry_open_until_ms"):
        assert type(row[key]) is int, key


def test_wire_text_keeps_the_venues_digits_and_trims_a_long_expansion():
    assert decimal_text(D("97250.1")) == "97250.1"
    assert decimal_text(D("0.00001234")) == "0.00001234"
    assert decimal_text(D("1.0")) == "1.0"
    assert decimal_text(D("1234.567890123456789012345678")) == "1234.56789012"
    assert decimal_text(D("1E+3")) == "1000"
    assert decimal_text(D("0.000000123456789012345")) == "0.000000123456789012"


def test_the_snapshot_names_every_symbol_of_the_recipe_once_in_its_order():
    now = T_CRASH + 15_000
    btc, xau = row_at("BTCUSDT", CRASH, now), row_at("XAUUSDT", CRASH, now)
    snapshot = build_snapshot([xau, btc], now)
    assert tuple(snapshot) == SNAPSHOT_KEYS
    assert snapshot["v"] == 1
    assert snapshot["strategy"] == "v2.1"
    assert snapshot["now_ms"] == now
    assert snapshot["as_of_ms"] == T_CRASH, "the 15m close the reading was made for"
    assert snapshot["fresh_until_ms"] > snapshot["as_of_ms"] + 15 * MIN
    assert [r["symbol"] for r in snapshot["rows"]] == [
        *recipe.CRYPTO_SYMBOLS, *recipe.NON_CRYPTO_SYMBOLS]
    by_symbol = {r["symbol"]: r for r in snapshot["rows"]}
    assert by_symbol["BTCUSDT"] == btc and by_symbol["XAUUSDT"] == xau
    # A symbol nobody handed in is named unread. It is not left out.
    assert by_symbol["ETHUSDT"] == {
        "symbol": "ETHUSDT", "base": "ETH", "tier": recipe.TIER_CRYPTO,
        "state": "unread", "reason": "not_read"}
    assert snapshot["counts"] == {"symbols": 26, "read": 2, "unread": 24}
    assert snapshot["recipe"] == recipe.describe_recipe()


def test_a_snapshot_refuses_a_row_it_cannot_place():
    now = T_CRASH + 15_000
    btc = row_at("BTCUSDT", CRASH, now)
    with pytest.raises(ValueError):
        build_snapshot([btc, btc], now)
    with pytest.raises(ValueError):
        build_snapshot([{**btc, "symbol": "DOGEUSDT"}], now)
    with pytest.raises(ValueError):
        build_snapshot([{**btc, "size": "1"}], now)


def test_the_entry_window_is_read_against_the_readers_clock():
    """The row holds the deadline; whoever renders it asks with its own clock.
    A card drawn 31 minutes after the flip must not say the entry is open
    because the snapshot was computed when it was."""
    row = row_at("BTCUSDT", DRIFT, T_CRASH + 15_000)
    assert entry_state_at(row, T_CRASH + 15_000) == ENTRY_OPEN
    assert entry_state_at(row, T_CRASH + 30 * MIN) == ENTRY_OPEN
    assert entry_state_at(row, T_CRASH + 30 * MIN + 1) == CLOSE_ONLY_STALE_FLIP
    assert entry_state_at(row, T_CRASH + 600 * MIN) == CLOSE_ONLY_STALE_FLIP
    assert entry_state_at(row_at("XAUUSDT", UPTREND, T_UP + 15_000),
                          T_UP + 15_000) == CLOSE_ONLY_NON_CRYPTO
    assert entry_state_at({**row, "entry_rule": "age_unknown", "entry_open_until_ms": None},
                          T_CRASH + 600 * MIN) == ENTRY_OPEN_AGE_UNKNOWN


@pytest.mark.parametrize("broken", [
    {"entry_open_until_ms": None},
    {"entry_open_until_ms": "soon"},
    {"entry_open_until_ms": True},
    {"entry_rule": "anything"},
    {"entry_rule": None},
    {"state": "unread"},
])
def test_a_row_whose_window_cannot_be_read_is_not_an_open_entry(broken):
    row = {**row_at("BTCUSDT", DRIFT, T_CRASH + 15_000), **broken}
    assert entry_state_at(row, T_CRASH + 15_000) is None
    assert entry_state_at(unread_row("BTCUSDT", "NetworkError"), T_CRASH) is None
    assert entry_state_at({}, T_CRASH) is None

"""The v2.1 snapshot and its flips: what the Telegram bot and the website are handed.

One row per symbol of the recipe. A row that was read carries the signal as
facts (a side, prices, a ratio, times); a row that was not read carries a
reason and nothing else. There is no order on it: no size, no quantity, no
margin, no leverage, no order type. The window in which a flip is an entry is
on the row as a deadline, because the answer depends on the clock of whoever
reads it.

A flip is a change of side between two readings, announced at most once per
signal bar, the way the live engine acts on it. The first reading of a symbol
announces nothing, an unread row changes nothing, and the record of sides
survives a restart in a file that is never written over when it cannot be
read.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from bot.core.v21 import flips, recipe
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
    is_current_at,
    read_row,
    unread_row,
    waits_for_next_bar,
)
from bot.utils import json_store
from bot.utils.json_store import StoreUnreadable
from bot.utils.paths import REPO_ROOT
from tests import conftest
from tests import v21_reference as ref
from tests.test_v21_signal_rules import (
    CRASH,
    DRIFT,
    RECOVERY,
    T_CRASH,
    T_RECOVERY,
    T_UP,
    UPTREND,
    view_at,
)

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
    assert row["acted_side"] is None, "nothing is on the flip record until it is recorded"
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
    assert D(row["take_profit_ref"]) == pytest.approx(
        close + recipe.TP_ATR_MULT * atr, rel=D("1e-9"))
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
    failed = unread_row("BTCUSDT", "read_failed", "NetworkError")
    for row, reason, detail in ((stale, "stale_data", None),
                                (short, "insufficient_history", None),
                                (failed, "read_failed", "NetworkError")):
        assert tuple(row) == UNREAD_ROW_KEYS
        assert row == {"symbol": "BTCUSDT", "base": "BTC", "tier": recipe.TIER_CRYPTO,
                       "state": "unread", "reason": reason, "detail": detail}
    with pytest.raises(KeyError):
        unread_row("DOGEUSDT", "read_failed", "NetworkError")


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
                   "state": "unread", "reason": "no_signal", "detail": None}


def test_no_key_on_the_snapshot_is_an_order_a_balance_or_a_dollar_figure():
    now = T_CRASH + 15_000
    snapshot = build_snapshot(
        [row_at("BTCUSDT", CRASH, now), row_at("XAUUSDT", CRASH, now),
         unread_row("ETHUSDT", "read_failed", "TimeoutError")], now)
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
        "state": "unread", "reason": "not_read", "detail": None}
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
    assert entry_state_at(unread_row("BTCUSDT", "read_failed", "NetworkError"), T_CRASH) is None
    assert entry_state_at({}, T_CRASH) is None


def test_a_snapshot_is_current_up_to_its_deadline_on_the_readers_clock():
    """Through the deadline, and not one millisecond after. The website and
    the Telegram card both ask this, each with its own clock."""
    now = T_CRASH + 15_000
    snapshot = build_snapshot([row_at("BTCUSDT", CRASH, now)], now)
    until = snapshot["fresh_until_ms"]
    assert until == T_CRASH + 20 * MIN, "the next 15m close, and five minutes for its read"
    assert is_current_at(snapshot, now) is True
    assert is_current_at(snapshot, until) is True
    assert is_current_at(snapshot, until + 1) is False
    assert is_current_at(snapshot, until + 600 * MIN) is False


@pytest.mark.parametrize("deadline", [None, "soon", True, [], {}])
def test_a_snapshot_whose_deadline_is_not_a_time_is_not_current(deadline):
    """Unreadable is never "current": a deadline nobody can read vouches for nothing."""
    now = T_CRASH + 15_000
    snapshot = {**build_snapshot([], now), "fresh_until_ms": deadline}
    assert is_current_at(snapshot, now) is False
    assert is_current_at({}, now) is False


def test_a_fraction_or_a_flag_is_not_a_deadline_even_where_it_would_compare_as_one():
    """Each of these passes a bare ``now <= until``. Neither is a time on the wire."""
    now = T_CRASH + 15_000
    snapshot = build_snapshot([], now)
    later = now + MIN
    assert is_current_at({**snapshot, "fresh_until_ms": later}, now) is True
    assert is_current_at({**snapshot, "fresh_until_ms": float(later)}, now) is False
    assert is_current_at({**snapshot, "fresh_until_ms": later + 0.5}, now) is False
    # True is the integer 1 to a comparison: at the epoch it would be a deadline.
    assert is_current_at({**snapshot, "fresh_until_ms": True}, 0) is False
    assert is_current_at({**snapshot, "fresh_until_ms": True}, 1) is False
    assert is_current_at({**snapshot, "fresh_until_ms": 1}, 1) is True, "the integer itself is a time"


def test_a_change_live_has_not_acted_on_waits_for_the_next_bar():
    """Live acts on one flip per signal bar. A row whose record still holds the
    other side says so; a row with no record says nothing of the kind."""
    row = row_at("BTCUSDT", DRIFT, T_CRASH + 15_000)
    other = {"long": "short", "short": "long"}[row["side"]]
    assert waits_for_next_bar({**row, "acted_side": other}) is True
    assert waits_for_next_bar({**row, "acted_side": row["side"]}) is False
    assert waits_for_next_bar(row) is False, "nothing recorded yet is not a held change"
    for unknown in ("", "flat", 1, True):
        assert waits_for_next_bar({**row, "acted_side": unknown}) is False
    assert waits_for_next_bar(unread_row("BTCUSDT", "read_failed", "NetworkError")) is False
    assert waits_for_next_bar({}) is False
    # A row that is not a reading holds no change, whatever else is on it.
    assert waits_for_next_bar({**row, "acted_side": other, "state": "unread"}) is False


# --- flips: what is announced ------------------------------------------------
#
# On the shaped market the crash (75 minutes into a 4h bar) and the recovery
# (210 minutes into the same bar) are two changes of side inside ONE signal
# bar. Live acts on the first and leaves its target there until the next bar.

AFTER = [*RECOVERY, RECOVERY[-1], RECOVERY[-1]]   # two flat candles: the rest of that bar
NEXT_BAR = [*AFTER, AFTER[-1]]                    # the first 15m candle of the next 4h bar
T_DRIFT = ref.close_time(DRIFT)
T_AFTER = ref.close_time(AFTER)
T_NEXT_BAR = ref.close_time(NEXT_BAR)
FOUR_HOURS = recipe.FOUR_HOUR_MS


def reading(closes: list[float], t: int, symbols=("BTCUSDT",)) -> list[dict]:
    """The rows of one reading, 15 seconds after the 15m close at ``t``."""
    return [row_at(symbol, closes, t + 15_000) for symbol in symbols]


def test_the_shaped_market_flips_twice_inside_one_signal_bar():
    """The fixture can produce the state the tests below name."""
    up, crash, recovery, after, later = (
        reading(closes, t)[0] for closes, t in (
            (UPTREND, T_UP), (CRASH, T_CRASH), (RECOVERY, T_RECOVERY), (AFTER, T_AFTER),
            (NEXT_BAR, T_NEXT_BAR)))
    assert [r["side"] for r in (up, crash, recovery, after, later)] == [
        "long", "short", "long", "long", "long"]
    assert up["bar_ts"] == crash["bar_ts"] == recovery["bar_ts"] == after["bar_ts"]
    assert later["bar_ts"] == crash["bar_ts"] + FOUR_HOURS


def test_the_first_reading_records_the_side_and_announces_nothing():
    record: dict = {}
    rows = reading(UPTREND, T_UP)
    assert flips.apply_rows(record, rows) == ([], True)
    assert record == {"v": 1, "symbols": {"BTCUSDT": {"side": "long", "last_flip_bar": None}}}
    # The same side on the next reading is nothing, and there is nothing to write.
    assert flips.apply_rows(record, rows) == ([], False)


def test_a_change_of_side_is_one_flip_on_the_bar_it_happened():
    record: dict = {}
    flips.apply_rows(record, reading(UPTREND, T_UP))
    crash = reading(CRASH, T_CRASH)
    got, changed = flips.apply_rows(record, crash)
    assert changed
    assert got == [{
        "symbol": "BTCUSDT", "base": "BTC", "tier": recipe.TIER_CRYPTO,
        "from_side": "long", "side": "short", "bar_ts": crash[0]["bar_ts"],
    }]
    assert record["symbols"]["BTCUSDT"] == {"side": "short", "last_flip_bar": crash[0]["bar_ts"]}
    # Still short two hours later: it is not announced again.
    assert flips.apply_rows(record, reading(DRIFT, T_DRIFT)) == ([], False)


def test_a_second_change_inside_the_same_signal_bar_waits_for_the_next_bar():
    """Live turns a change of side into a target at most once per signal bar.
    The recovery is the second change in the bar the crash flipped: it is not
    announced, and the record stays on the side the first flip went to."""
    record: dict = {}
    flips.apply_rows(record, reading(UPTREND, T_UP))
    flips.apply_rows(record, reading(CRASH, T_CRASH))
    bar = record["symbols"]["BTCUSDT"]["last_flip_bar"]

    assert flips.apply_rows(record, reading(RECOVERY, T_RECOVERY)) == ([], False)
    assert record["symbols"]["BTCUSDT"] == {"side": "short", "last_flip_bar": bar}
    # The bar's last 15m close: the same bar, still held back.
    assert flips.apply_rows(record, reading(AFTER, T_AFTER)) == ([], False)

    # The first close of the next bar: now it is a flip.
    got, changed = flips.apply_rows(record, reading(NEXT_BAR, T_NEXT_BAR))
    assert changed
    assert [(f["from_side"], f["side"], f["bar_ts"]) for f in got] == [
        ("short", "long", bar + FOUR_HOURS)]
    assert record["symbols"]["BTCUSDT"] == {"side": "long", "last_flip_bar": bar + FOUR_HOURS}


def test_a_flip_on_a_later_bar_is_not_held_back_by_an_older_one():
    """The once-per-bar rule compares the bar of the last flip, not "a flip
    happened before": the same record flips again as soon as the bar differs."""
    record = {"v": 1, "symbols": {"BTCUSDT": {"side": "long", "last_flip_bar": 1}}}
    got, _ = flips.apply_rows(record, reading(CRASH, T_CRASH))
    assert [(f["from_side"], f["side"]) for f in got] == [("long", "short")]


def test_a_symbol_that_was_not_read_keeps_the_side_on_record():
    """Unread is not a side. A reading that could not see BTC changes nothing
    for BTC, and the flip is told from the side that was on record before."""
    record: dict = {}
    flips.apply_rows(record, reading(UPTREND, T_UP))
    before = json.loads(json.dumps(record))
    unread = [unread_row("BTCUSDT", "stale_data"), unread_row("ETHUSDT", "read_failed", "X")]
    assert flips.apply_rows(record, unread) == ([], False)
    assert record == before
    got, _ = flips.apply_rows(record, reading(CRASH, T_CRASH))
    assert [(f["from_side"], f["side"]) for f in got] == [("long", "short")]


def test_every_symbol_has_its_own_record_and_non_crypto_flips_are_named_as_such():
    record: dict = {}
    both = ("BTCUSDT", "XAUUSDT")
    assert flips.apply_rows(record, reading(UPTREND, T_UP, both)) == ([], True)
    # The crash flips BTC at once. Gold reads closed 2h bars: nothing yet.
    got, _ = flips.apply_rows(record, reading(CRASH, T_CRASH, both))
    assert [(f["symbol"], f["tier"]) for f in got] == [("BTCUSDT", recipe.TIER_CRYPTO)]
    # Once gold's 2h bar has closed it flips too, and BTC does not flip again.
    got, _ = flips.apply_rows(record, reading(DRIFT, T_DRIFT, both))
    assert [(f["symbol"], f["tier"], f["from_side"], f["side"]) for f in got] == [
        ("XAUUSDT", recipe.TIER_NON_CRYPTO, "long", "short")]


@pytest.mark.parametrize("held", [
    None, "long", {}, {"side": "up"}, {"side": None, "last_flip_bar": 5}, ["long"],
])
def test_a_record_entry_that_is_not_a_side_is_a_first_sight(held):
    """What was on record cannot be told, so nobody can say the side changed:
    the reading is recorded and nothing is announced."""
    record = {"v": 1, "symbols": {"BTCUSDT": held}}
    assert flips.apply_rows(record, reading(CRASH, T_CRASH)) == ([], True)
    assert record["symbols"]["BTCUSDT"] == {"side": "short", "last_flip_bar": None}


def test_a_row_without_a_side_is_not_recorded():
    record: dict = {"v": 1, "symbols": {}}
    row = {**reading(CRASH, T_CRASH)[0], "side": "sideways"}
    assert flips.apply_rows(record, [row]) == ([], False)
    assert record == {"v": 1, "symbols": {}}


def test_no_flip_carries_an_order_field():
    record: dict = {}
    flips.apply_rows(record, reading(UPTREND, T_UP))
    got, _ = flips.apply_rows(record, reading(CRASH, T_CRASH))
    assert got and tuple(got[0]) == ("symbol", "base", "tier", "from_side", "side", "bar_ts")
    # The record's own keys are symbols; what is checked is what it holds per symbol.
    assert tuple(record) == ("v", "symbols")
    for key in [*all_keys(got), *all_keys(list(record["symbols"].values()))]:
        assert not any(word in key.lower() for word in ORDER_WORDS), key


# --- the record on disk -------------------------------------------------------


def test_the_record_lives_in_the_bots_data_directory_wherever_the_process_stands(
        tmp_path, monkeypatch):
    # The harness says where this process keeps state: the repository's data/
    # in the serial gate, and a root of its own for a parallel worker, which
    # it returns as an absolute path that replaces the left-hand side.
    home = REPO_ROOT / conftest._runtime_state_path("data/v21_flip_state.json")
    assert flips.flip_record_path() == home
    monkeypatch.chdir(tmp_path)
    assert flips.flip_record_path() == home


def test_the_harness_cleans_the_record_around_every_test():
    # A state file nothing cleans outlives the test that wrote it, and the run
    # after it: the next test's first sight of a market would read as a flip.
    path = flips.flip_record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    try:
        conftest._clean_runtime_state()
        assert not path.exists()
    finally:
        path.unlink(missing_ok=True)


def test_the_record_survives_a_restart(tmp_path):
    path = tmp_path / "flips.json"
    assert flips.record_reading(reading(UPTREND, T_UP), path=path) == []
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "v": 1, "symbols": {"BTCUSDT": {"side": "long", "last_flip_bar": None}}}
    # A new process holds nothing in memory. The file is the record.
    got = flips.record_reading(reading(CRASH, T_CRASH), path=path)
    assert [(f["symbol"], f["from_side"], f["side"]) for f in got] == [
        ("BTCUSDT", "long", "short")]
    # And the same reading again does not announce it twice.
    assert flips.record_reading(reading(CRASH, T_CRASH), path=path) == []


def test_a_reading_that_changes_nothing_writes_nothing(tmp_path, monkeypatch):
    path = tmp_path / "flips.json"
    flips.record_reading(reading(UPTREND, T_UP), path=path)
    writes: list = []
    real = json_store.atomic_write_json
    monkeypatch.setattr(json_store, "atomic_write_json",
                        lambda *a, **k: (writes.append(a), real(*a, **k))[1])
    flips.record_reading(reading(UPTREND, T_UP), path=path)
    assert writes == [], "the same sides again are not a write"
    flips.record_reading(reading(CRASH, T_CRASH), path=path)
    assert len(writes) == 1, "and a flip is one"


def test_recording_puts_the_side_live_would_be_holding_on_the_row(tmp_path):
    path = tmp_path / "flips.json"
    up = reading(UPTREND, T_UP)
    flips.record_reading(up, path=path)
    assert (up[0]["side"], up[0]["acted_side"]) == ("long", "long")
    flips.record_reading(reading(CRASH, T_CRASH), path=path)

    # The second change inside the bar: the UT Bot says long, live still holds short.
    recovery = [*reading(RECOVERY, T_RECOVERY), unread_row("ETHUSDT", "stale_data")]
    assert flips.record_reading(recovery, path=path) == []
    assert (recovery[0]["side"], recovery[0]["acted_side"]) == ("long", "short")
    assert "acted_side" not in recovery[1], "an unread row gains no side"
    build_snapshot(recovery, T_RECOVERY + 15_000)   # still rows the snapshot publishes

    later = reading(NEXT_BAR, T_NEXT_BAR)
    assert len(flips.record_reading(later, path=path)) == 1
    assert (later[0]["side"], later[0]["acted_side"]) == ("long", "long")


@pytest.mark.parametrize("content", [
    "{not json",
    "[]",
    json.dumps({"v": 2, "symbols": {}}),
    json.dumps({"v": 1, "symbols": ["BTCUSDT"]}),
    json.dumps({"symbols": "none"}),
])
def test_a_record_that_cannot_be_read_announces_nothing_and_is_not_written_over(
        tmp_path, content):
    """A file that is there and will not read is somebody's record. Reading it
    as empty would call every symbol a first sight and then save that over it."""
    path = tmp_path / "flips.json"
    path.write_text(content, encoding="utf-8")
    rows = reading(CRASH, T_CRASH)
    with pytest.raises(StoreUnreadable):
        flips.record_reading(rows, path=path)
    assert path.read_text(encoding="utf-8") == content
    assert rows[0]["acted_side"] is None


def test_an_empty_file_is_a_fresh_start(tmp_path):
    path = tmp_path / "flips.json"
    path.write_text("", encoding="utf-8")
    assert flips.record_reading(reading(UPTREND, T_UP), path=path) == []
    assert json.loads(path.read_text(encoding="utf-8"))["symbols"]["BTCUSDT"]["side"] == "long"


def test_a_flip_is_announced_only_once_it_is_on_record(tmp_path, monkeypatch):
    """A write that did not land announces nothing. Announced first, the same
    flip would be found and announced again on every reading until the disk
    came back."""
    path = tmp_path / "flips.json"
    flips.record_reading(reading(UPTREND, T_UP), path=path)
    before = path.read_text(encoding="utf-8")

    def full_disk(*_a, **_k):
        raise OSError("no space left on device")

    with monkeypatch.context() as m:
        m.setattr(json_store, "atomic_write_json", full_disk)
        rows = reading(CRASH, T_CRASH)
        with pytest.raises(OSError):
            flips.record_reading(rows, path=path)
        assert rows[0]["acted_side"] is None
    assert path.read_text(encoding="utf-8") == before

    got = flips.record_reading(reading(CRASH, T_CRASH), path=path)
    assert [(f["from_side"], f["side"]) for f in got] == [("long", "short")]

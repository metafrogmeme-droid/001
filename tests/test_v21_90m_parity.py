"""Parity: ``bot/core/v21_90m`` against the live 90m checker's own answers.

The live v2.1 bot reads its crypto signal with ``rcbot_check.py`` in mode
``90m_ib`` (md5 ``e59666e5958f01f831f591cdf97fa081``). Its answers on frozen
candles were recorded once, by ``make_golden.py`` beside a verbatim copy of
that checker, into ``tests/fixtures/v21_90m/golden_rcbot_90m.json``: 35 cases
over BTC, ETH, SUI, DOT and ZEC, picked where the side flips, where the chop
gate holds a flip, and where nothing changes. The fixture is committed
byte-for-byte as delivered (its md5 is pinned below);
``tests/build_v21_90m_golden.py`` regenerates it from a checker path, by hand.

The port must give the same answer for every case: side, 4h trend, gate,
multiplier, bar count, whether the last bar is closed, and when the side first
showed, exactly; the ATR, the trail and the slope within the checker's own
rounding (it prints six decimals and computes in floats).

The candles reach the port as they do in production: as the floats the
exchange library hands over.
"""
from __future__ import annotations

import functools
import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from bot.core.v21.bars import candles_from_rows
from bot.core.v21_90m import recipe
from bot.core.v21_90m.bars import quarter_window, trend_window
from bot.core.v21_90m.signal import (
    PENDING_CHOP_GATE,
    PENDING_NEXT_BAR,
    flip_first_seen,
    gate_holds,
    read_check,
    replay_strategy,
    trend_bias,
    trend_multiplier,
)

GOLDEN = Path(__file__).parent / "fixtures" / "v21_90m" / "golden_rcbot_90m.json"
GOLDEN_MD5 = "fcb3d10aa1276c79deea744377668806"
#: The checker rounds the ATR and the trail to six decimals.
ROUNDED_TOLERANCE = Decimal("0.000001")


@functools.lru_cache(maxsize=None)
def golden() -> dict:
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


@functools.lru_cache(maxsize=None)
def series(symbol: str) -> tuple[list, list]:
    rows = golden()["series"][symbol]
    return candles_from_rows(rows["15m"]), candles_from_rows(rows["4h"])


def cases() -> list[dict]:
    return golden()["cases"]


def case_id(case: dict) -> str:
    return f"{case['symbol']}-{case['now_ms']}-{case['kind']}"


def test_the_fixture_is_the_one_delivered():
    assert hashlib.md5(GOLDEN.read_bytes()).hexdigest() == GOLDEN_MD5


def test_the_fixture_was_made_under_this_recipe():
    ref = golden()["reference_constants"]
    assert Decimal(repr(ref["KV"])) == recipe.KV
    assert ref["ATR_PERIOD"] == recipe.ATR_PERIOD
    assert Decimal(repr(ref["SLOPE_GATE"])) == recipe.SLOPE_GATE
    assert ref["SLOPE_EMA_LEN"] == recipe.SLOPE_EMA_LEN
    assert ref["SLOPE_LOOKBACK"] == recipe.SLOPE_LOOKBACK


def test_the_cases_cover_a_flip_a_held_flip_and_no_change():
    kinds = {c["kind"] for c in cases()}
    assert kinds == {"flip_passes_gate", "flip_gate_hold", "no_change"}
    assert len(cases()) == 35
    # A held case is one the gate really held, and a passing flip is one it did not.
    for case in cases():
        if case["kind"] == "flip_gate_hold":
            assert case["gate_holds_at_0_15"] is True
        if case["kind"] == "flip_passes_gate":
            assert case["gate_holds_at_0_15"] is False


@pytest.mark.parametrize("case", cases(), ids=case_id)
def test_the_port_answers_as_the_checker_did(case):
    c15, c4 = series(case["symbol"])
    now = case["now_ms"]
    reading = read_check(c15, now)
    trend = trend_bias(c4, now)

    assert len(quarter_window(c15, now)) == case["n15"]
    assert len(trend_window(c4, now)) == case["n4h"]
    assert reading.bars == case["n90"]
    assert reading.bar_ts == case["last_bar_ts"]
    assert reading.bar_closed is case["last_bar_closed"]
    assert reading.close == Decimal(repr(case["last_close"]))
    assert reading.side.upper() == case["bias"]
    assert abs(reading.atr - Decimal(repr(case["atr14"]))) <= ROUNDED_TOLERANCE
    assert abs(reading.trail - Decimal(repr(case["trailing_stop"]))) <= ROUNDED_TOLERANCE

    expected_slope = case["slope"]
    if expected_slope is None:
        assert reading.slope is None
    else:
        assert reading.slope is not None
        # Floats against decimals: the checker's own error, relative.
        assert abs(reading.slope - Decimal(repr(expected_slope))) <= Decimal("1e-9") * (
            Decimal(1) + abs(Decimal(repr(expected_slope))))
    assert gate_holds(reading.slope) is case["gate_holds_at_0_15"]
    assert reading.gate_holds is case["gate_holds_at_0_15"]

    assert trend is not None and trend.upper() == case["htf_bias"]
    assert trend_multiplier(reading.side, trend) == Decimal(repr(case["trend_mult_for_bias"]))

    seen = flip_first_seen(reading, now)
    assert seen == case["bias_first_seen_ms"]
    assert max(0, (now - seen) // recipe.MINUTE_MS) == case["bias_age_min"]


@pytest.mark.parametrize(
    "case", [c for c in cases() if c["kind"] != "no_change"], ids=case_id)
def test_the_replay_agrees_with_the_checker_on_every_flip_case(case):
    """Where the walk flips on the close the checker was asked about, the
    first close it records is the checker's own. Where it does not, the
    reason is one of the checker's: the side already stood, the gate held, or
    the bar already flipped."""
    c15, _ = series(case["symbol"])
    now = case["now_ms"]
    replay = replay_strategy(c15, now)
    assert replay.reading.side.upper() == case["bias"]
    if replay.flip_at_ms == now:
        assert case["gate_holds_at_0_15"] is False
        assert replay.side == replay.reading.side
        assert replay.first_seen_ms == case["bias_first_seen_ms"]
    elif replay.side != replay.reading.side:
        assert replay.pending in (PENDING_CHOP_GATE, PENDING_NEXT_BAR)
        if replay.pending == PENDING_CHOP_GATE:
            assert case["gate_holds_at_0_15"] is True
    else:
        assert replay.pending is None


def test_the_replay_flips_on_some_golden_flip_and_holds_some_golden_hold():
    """The parametrised check above is vacuous if no case reaches its arms."""
    flipped = held = 0
    for case in cases():
        replay = replay_strategy(series(case["symbol"])[0], case["now_ms"])
        flipped += replay.flip_at_ms == case["now_ms"]
        held += replay.pending == PENDING_CHOP_GATE
    assert flipped and held


def test_a_reading_is_the_same_from_floats_and_from_the_venues_text():
    """The exchange library parses the venue's text with ``float()``; the port
    reads each float as the shortest decimal that prints it, so the two
    agree digit for digit."""
    case = cases()[0]
    rows = golden()["series"][case["symbol"]]["15m"]
    as_text = candles_from_rows([[r[0], *(repr(v) for v in r[1:5])] for r in rows])
    from_floats = series(case["symbol"])[0]
    a, b = read_check(from_floats, case["now_ms"]), read_check(as_text, case["now_ms"])
    assert (a.side, a.atr, a.trail, a.slope) == (b.side, b.atr, b.trail, b.slope)

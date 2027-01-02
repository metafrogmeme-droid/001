"""Parity: ``bot/core/v21`` against the live v2.1 strategy's own code.

The live strategy lives in another repository (runeclaw-bitget-bot). Its
answers were recorded once, by ``tests/build_v21_golden.py``, into two
fixtures:

* ``v21_golden_public.json``: 48 hours of 15m ticks on frozen public candles
  (BTC, WIF and gold), with what ``strategy.evaluate_symbol``,
  ``strategy.trend_multiplier``, ``orders.stop_price``,
  ``orders.take_profit_price`` and the engine's two entry rules returned under
  the live recipe;
* ``v21_golden_synthetic.json``: the same answers on a seeded 26-pair market
  whose candles are regenerated here from the seed.

This port must return the same thing, digit for digit. The candles reach it
the way they do in production: as the floats the exchange library hands over.

Two rules have a pin of their own, each with a companion that changes the
constant and watches the pin fail:

* the 4h trend factor: 1.0 with the trend, 0.5 against it;
* a flip older than 30 minutes is close-only, never an entry.

The seeded market is also checked against ``tests/v21_reference.py``, an
independent float implementation, so the golden numbers are vouched for by
code that shares nothing with either side.
"""
from __future__ import annotations

import ast
import functools
import json
from bisect import bisect_right
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path

import pytest

from bot.core.v21 import recipe
from bot.core.v21.bars import candles_from_rows
from bot.core.v21.signal import (
    CLOSE_ONLY_NON_CRYPTO,
    CLOSE_ONLY_STALE_FLIP,
    ENTRY_OPEN,
    ENTRY_OPEN_AGE_UNKNOWN,
    entry_rule,
    evaluate_symbol,
    exit_levels,
    trend_multiplier,
)
from bot.core.v21.snapshot import decimal_text, entry_state_at, read_row
from tests import build_v21_golden as build_golden
from tests import v21_reference as ref
from tests.build_v21_golden import coverage

D = Decimal
FIXTURES = Path(__file__).parent / "fixtures"
PUBLIC = "public"
SYNTHETIC = "synthetic"
INTERVAL_MS = {"15m": recipe.CHECK_MS, "1H": recipe.HOUR_MS, "4H": recipe.FOUR_HOUR_MS}
THIRTY_MINUTES_MS = 30 * 60_000


@functools.lru_cache(maxsize=None)
def fixture(kind: str) -> dict:
    return json.loads((FIXTURES / f"v21_golden_{kind}.json").read_text(encoding="utf-8"))


# --- the candles, served as the engine was served ---------------------------


@functools.lru_cache(maxsize=None)
def public_candles(symbol: str) -> dict:
    """The frozen candles of ``symbol`` and the close time of each."""
    out = {}
    for interval, rows in fixture(PUBLIC)["symbols"][symbol]["candles"].items():
        # The venue printed strings. The exchange library parses each with
        # float(), and that is what the feed hands to candles_from_rows.
        candles = candles_from_rows([[r[0], *(float(v) for v in r[1:5])] for r in rows])
        out[interval] = (candles, [c.ts + INTERVAL_MS[interval] for c in candles])
    return out


@functools.lru_cache(maxsize=None)
def synthetic_path(symbol: str) -> list:
    g = fixture(SYNTHETIC)["generator"]
    return ref.synthetic_15m(ref.SYMBOLS.index(symbol), g["seed"], g["count"], g["start_ms"])


@functools.lru_cache(maxsize=None)
def served_rows(symbol: str, now: int) -> dict:
    """The seeded market's rows for ``symbol`` at ``now``, as floats."""
    return ref.served(symbol, ref.expand(synthetic_path(symbol), now))


@functools.lru_cache(maxsize=None)
def synthetic_view(symbol: str, now: int) -> dict:
    return {k: candles_from_rows(rows) for k, rows in served_rows(symbol, now).items()}


def view(kind: str, symbol: str, now: int) -> dict:
    """``{"15m", "1H", "4H"}`` candles for one symbol at one time."""
    if kind == SYNTHETIC:
        return synthetic_view(symbol, now)
    limits = fixture(PUBLIC)["symbols"][symbol]["limits"]
    out = {}
    for interval, (candles, closes) in public_candles(symbol).items():
        # The newest of the `limit` candles the engine asks for is still
        # forming and is never read: the view is the `limit - 1` closed ones.
        end = bisect_right(closes, now)
        out[interval] = candles[max(0, end - (limits[interval] - 1)):end]
    return out


def golden_ticks(kind: str, symbols=None, stride: int = 1):
    """``(symbol, now_ms, row)`` for every recorded tick; ``row`` keyed by column."""
    doc = fixture(kind)
    offset = doc["window"]["tick_offset_ms"]
    for symbol, entry in doc["symbols"].items():
        if symbols is not None and symbol not in symbols:
            continue
        for values in entry["ticks"][::stride]:
            row = dict(zip(entry["tick_columns"], values, strict=True))
            yield symbol, row["t"] + offset, row


def golden_probes(kind: str):
    """``(symbol, probe)`` for every moment the live engine was asked about a flip."""
    for symbol, entry in fixture(kind)["symbols"].items():
        for values in entry["probes"]:
            yield symbol, dict(zip(entry["probe_columns"], values, strict=True))


def signalled(kind: str):
    return [(s, now, row) for s, now, row in golden_ticks(kind) if row["side"] is not None]


def dec(text):
    return None if text is None else D(text)


# --- the comparisons --------------------------------------------------------


def signal_mismatches(kind: str, *, symbols=None, stride: int = 1) -> list[str]:
    """Where the port's signal differs from what the live code returned."""
    out: list[str] = []
    for symbol, now, want in golden_ticks(kind, symbols, stride):
        c = view(kind, symbol, now)
        got = evaluate_symbol(symbol, history=c["1H"], quarter=c["15m"],
                              trend_candles=c["4H"], now_ms=now)
        signal = got.signal
        pairs = [
            ("fresh", got.fresh, want["fresh"]),
            ("ready", got.ready, want["ready"]),
            ("bars", got.bars, want["bars"]),
            ("bar_ts", got.bar_ts, want["bar_ts"]),
            ("trend", got.trend, want["trend"]),
            ("side", None if signal is None else signal.side, want["side"]),
            ("atr", None if signal is None else signal.atr, dec(want["atr"])),
            ("stop", None if signal is None else signal.stop, dec(want["stop"])),
            ("close", None if signal is None else signal.close, dec(want["close"])),
            ("prev_side", None if signal is None else signal.prev_side, want["prev_side"]),
            ("prev_stop", None if signal is None else signal.prev_stop, dec(want["prev_stop"])),
            ("atr_pct", got.atr_pct, dec(want["atr_pct"])),
        ]
        out.extend(f"{symbol} @{want['t']} {name}: port {mine!r}, live {theirs!r}"
                   for name, mine, theirs in pairs if mine != theirs)
    return out


def multiplier_mismatches() -> list[str]:
    """Where the port's 4h trend factor differs from the live one."""
    out = []
    for kind in (PUBLIC, SYNTHETIC):
        for symbol, _now, row in signalled(kind):
            mine = trend_multiplier(row["side"], row["trend"])
            if mine != D(row["trend_mult"]):
                out.append(f"{symbol} @{row['t']} {row['side']} in a {row['trend']} trend: "
                           f"port {mine}, live {row['trend_mult']}")
    return out


def entry_window_mismatches(kinds=(PUBLIC, SYNTHETIC)) -> list[str]:
    """Where the port's entry verdict differs from the live engine's."""
    out = []
    for kind in kinds:
        for symbol, probe in golden_probes(kind):
            c = view(kind, symbol, probe["now_ms"])
            got = entry_rule(symbol, history=c["1H"], quarter=c["15m"],
                             now_ms=probe["now_ms"], side=probe["side"])
            mine = (got.state, got.first_close_ms, got.age_ms)
            theirs = (probe["verdict"], probe["first_close_ms"], probe["age_ms"])
            if mine != theirs:
                out.append(f"{symbol} @{probe['now_ms']} {probe['side']}: "
                           f"port {mine}, live {theirs}")
    return out


def live_order_price(level: Decimal, tick: Decimal, side: str) -> Decimal:
    """A level snapped to the venue tick the way the live order builder snaps it:
    the stop toward the entry, the take-profit away from it. Both round up for
    a long and down for a short."""
    rounding = ROUND_UP if side == recipe.LONG else ROUND_DOWN
    return (level / tick).to_integral_value(rounding=rounding) * tick


def level_mismatches() -> list[str]:
    """Where the port's stop and take-profit differ from the live order prices."""
    out = []
    for kind in (PUBLIC, SYNTHETIC):
        ticks = {s: D(e["price_tick"]) for s, e in fixture(kind)["symbols"].items()}
        for symbol, _now, row in signalled(kind):
            levels = exit_levels(row["side"], D(row["close"]), D(row["atr"]))
            for name, level, want in (("stop", levels.stop, row["stop_price"]),
                                      ("take-profit", levels.take_profit, row["tp_price"])):
                mine = None if level is None else live_order_price(level, ticks[symbol], row["side"])
                if mine != D(want):
                    out.append(f"{symbol} @{row['t']} {row['side']} {name}: "
                               f"port {mine}, live {want}")
    return out


# --- the fixtures are what they say they are --------------------------------


def test_the_golden_was_recorded_from_the_recipe_that_runs_live():
    """The other side of the comparison is the live recipe, not the older
    README. These are the numbers the live strategy's own config parser held
    when the answers were recorded."""
    for kind in (PUBLIC, SYNTHETIC):
        source = fixture(kind)["source"]
        parsed = source["recipe_as_parsed"]
        assert source["repository"] == "metafrogmeme-droid/runeclaw-bitget-bot"
        assert source["commit"].startswith("93d6c5dd")
        assert D(parsed["kv"]) == recipe.KV == D("1.0")
        assert parsed["atr_period"] == recipe.ATR_PERIOD == 14
        assert parsed["warmup_bars"] == recipe.WARMUP_BARS == 249
        assert parsed["crypto_bar_minutes"] == recipe.CRYPTO_BAR_MINUTES == 240
        assert parsed["crypto_evaluation"] == recipe.CRYPTO_EVALUATION == "intrabar"
        assert parsed["non_crypto_bar_minutes"] == recipe.NON_CRYPTO_BAR_MINUTES == 120
        assert parsed["non_crypto_evaluation"] == recipe.NON_CRYPTO_EVALUATION == "bar_close"
        assert (parsed["ema_fast"], parsed["ema_slow"]) == (
            recipe.TREND_EMA_FAST, recipe.TREND_EMA_SLOW) == (20, 50)
        assert D(parsed["counter_trend_mult"]) == recipe.TREND_MULT_AGAINST == D("0.5")
        assert D(parsed["sl_atr_mult"]) == recipe.STOP_ATR_MULT == D("3.0")
        # The source's config file states the multiple of 29 Nov 2026. Its
        # code was asked at this repo's own, which the builder reads from the
        # recipe and records beside the config's name.
        assert D(parsed["tp_atr_mult"]) == recipe.TP_ATR_MULT
        assert source["config_overrides"] == build_golden.source_overrides()
        assert source["config_overrides"]["execution.tp_atr_mult"] == str(recipe.TP_ATR_MULT)
        assert D(parsed["tp_fraction"]) == recipe.TP_FRACTION == D("0.5")
        assert parsed["stale_flip_max_age_minutes"] == recipe.STALE_FLIP_MAX_AGE_MINUTES == 30
        assert parsed["non_crypto_close_only"] is True
        assert parsed["initial_entry"] == "on_flip"


def test_the_builder_asks_the_source_at_the_recipes_own_multiple(monkeypatch):
    """The builder types no take-profit multiple. It hands the source's config
    the recipe's constant when it is run, so a recipe that moves without a
    rebuild disagrees with what the fixtures recorded, and the test above
    fails."""
    recorded = fixture(PUBLIC)["source"]["config_overrides"]
    assert build_golden.source_overrides() == recorded
    monkeypatch.setattr(recipe, "TP_ATR_MULT", D("7.5"))
    moved = build_golden.source_overrides()
    assert moved["execution.tp_atr_mult"] == "7.5"
    assert {k: v for k, v in moved.items() if k != "execution.tp_atr_mult"} == (
        build_golden.SOURCE_OVERRIDES)
    assert moved != recorded


def test_the_reference_takes_its_take_profit_multiple_from_the_recipe():
    """A source shape no run can see: a ``6.0`` typed into the reference would
    equal the recipe today and stay behind it tomorrow. The one assignment of
    ``TP_ATR`` reads ``recipe.TP_ATR_MULT`` and holds no number."""
    tree = ast.parse(Path(ref.__file__).read_text(encoding="utf-8"))
    assigned = [node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "TP_ATR" for t in node.targets)]
    assert len(assigned) == 1
    value = assigned[0].value
    assert [ast.unparse(n) for n in ast.walk(value) if isinstance(n, ast.Attribute)] == [
        "recipe.TP_ATR_MULT"]
    assert not [n for n in ast.walk(value) if isinstance(n, ast.Constant)]
    assert ref.TP_ATR == float(recipe.TP_ATR_MULT)


def test_the_public_candles_are_closed_whole_and_on_the_grid():
    doc = fixture(PUBLIC)
    assert set(doc["symbols"]) == {"BTCUSDT", "WIFUSDT", "XAUUSDT"}
    first, last = doc["window"]["first_tick_ms"], doc["window"]["last_tick_ms"]
    assert (last - first) // recipe.CHECK_MS + 1 == 192, "48 hours of 15m ticks"
    for symbol, entry in doc["symbols"].items():
        rule = recipe.rule_for(symbol)
        assert entry["limits"] == {"15m": recipe.QUARTER_LIMIT, "1H": rule.history_limit,
                                   "4H": recipe.TREND_CANDLE_LIMIT}, symbol
        assert len(entry["ticks"]) == 192
        for interval, rows in entry["candles"].items():
            step = INTERVAL_MS[interval]
            stamps = [r[0] for r in rows]
            assert stamps == list(range(stamps[0], stamps[-1] + step, step)), (symbol, interval)
            assert stamps[-1] + step <= last, "no candle that was still forming"
            # Enough closed candles before the first tick for a full view.
            assert first - stamps[0] >= (entry["limits"][interval] - 1) * step, (symbol, interval)
            assert all(isinstance(v, str) for r in rows for v in r[1:5]), "as printed"


def test_a_float_carries_every_price_the_venue_printed():
    """The live bot parses the venue's strings; this port is handed floats.
    On every frozen candle the float's shortest repr is the printed number."""
    for entry in fixture(PUBLIC)["symbols"].values():
        for rows in entry["candles"].values():
            for row in rows:
                for printed in row[1:5]:
                    assert D(repr(float(printed))) == D(printed), printed


def test_the_golden_exercises_every_rule():
    """A fixture that never flips, or never meets the 30-minute line, would
    let every pin below pass on nothing."""
    public, synthetic = fixture(PUBLIC), fixture(SYNTHETIC)
    for doc in (public, synthetic):
        assert doc["coverage"] == coverage(doc), "the stored summary is the recorded data's"
        assert doc["coverage"]["sides"] == ["long", "short"]
        assert doc["coverage"]["multipliers"] == [[False, "0.5"], [True, "1"]]
        assert CLOSE_ONLY_NON_CRYPTO in doc["coverage"]["verdicts"]
        assert CLOSE_ONLY_STALE_FLIP in doc["coverage"]["verdicts"]
        assert ENTRY_OPEN in doc["coverage"]["verdicts"]
    assert public["coverage"]["flips"] >= 20
    assert public["coverage"]["trends"] == ["long", "short"]
    assert ENTRY_OPEN_AGE_UNKNOWN in public["coverage"]["verdicts"]
    assert public["coverage"]["boundary"] == [
        [THIRTY_MINUTES_MS, ENTRY_OPEN], [THIRTY_MINUTES_MS + 1, CLOSE_ONLY_STALE_FLIP]]
    assert set(synthetic["symbols"]) == set(recipe.universe()) == set(ref.SYMBOLS)
    assert len(signalled(PUBLIC)) > 500 and len(signalled(SYNTHETIC)) == 26 * 5


# --- parity -----------------------------------------------------------------


def test_the_port_matches_the_live_signal_on_frozen_public_candles():
    assert signal_mismatches(PUBLIC) == []


def test_the_port_matches_the_live_signal_on_the_seeded_market():
    assert signal_mismatches(SYNTHETIC) == []


def test_the_stop_and_take_profit_are_the_live_order_prices():
    """3 ATR and the recipe's take-profit multiple from the signal's close,
    snapped to the tick the way
    the live order builder snaps them, equal ``orders.stop_price`` and
    ``orders.take_profit_price`` for an entry at that close."""
    assert level_mismatches() == []


def test_the_snapshot_row_carries_what_the_live_code_returned():
    """The path production takes: candles in, one snapshot row out."""
    checked = 0
    for symbol, now, want in golden_ticks(PUBLIC, stride=12):
        c = view(PUBLIC, symbol, now)
        row = read_row(symbol, history=c["1H"], quarter=c["15m"], trend_candles=c["4H"],
                       now_ms=now)
        assert row["state"] == "read", (symbol, want["t"])
        assert row["side"] == want["side"]
        assert row["prev_side"] == want["prev_side"]
        assert row["bar_ts"] == want["bar_ts"]
        assert row["trend"] == want["trend"]
        assert D(row["close"]) == D(want["close"])
        assert row["atr"] == decimal_text(D(want["atr"]))
        assert row["ut_trail"] == decimal_text(D(want["stop"]))
        assert row["atr_pct"] == decimal_text(D(want["atr_pct"]))
        assert D(row["trend_multiplier"]) == D(want["trend_mult"])
        tick = D(fixture(PUBLIC)["symbols"][symbol]["price_tick"])
        assert live_order_price(D(row["stop_ref"]), tick, want["side"]) == D(want["stop_price"])
        assert live_order_price(D(row["take_profit_ref"]), tick, want["side"]) == D(want["tp_price"])
        checked += 1
    assert checked == 3 * 16


def test_the_snapshot_rows_window_gives_the_live_verdict_at_the_probes_clock():
    """A row is computed at one time and read at another. Read at the moment
    the live engine was asked, its deadline gives the engine's answer."""
    checked = set()
    for symbol, probe in golden_probes(PUBLIC):
        if probe["verdict"] == ENTRY_OPEN_AGE_UNKNOWN:
            continue          # asked about a side that was no longer showing
        c = view(PUBLIC, symbol, probe["now_ms"])
        row = read_row(symbol, history=c["1H"], quarter=c["15m"], trend_candles=c["4H"],
                       now_ms=probe["now_ms"])
        assert row["side"] == probe["side"]
        assert entry_state_at(row, probe["now_ms"]) == probe["verdict"], (symbol, probe)
        if probe["first_close_ms"] is not None:
            assert row["flip_first_close_ms"] == probe["first_close_ms"]
            # The same row, read later: past the deadline it is close-only.
            later = probe["first_close_ms"] + THIRTY_MINUTES_MS + 1
            assert entry_state_at(row, later) == CLOSE_ONLY_STALE_FLIP
            assert entry_state_at(row, later - 1) == ENTRY_OPEN
        checked.add(probe["verdict"])
    assert checked == {ENTRY_OPEN, CLOSE_ONLY_STALE_FLIP, CLOSE_ONLY_NON_CRYPTO}


def test_an_independent_float_reference_agrees_with_the_golden():
    """Code that shares nothing with the port or with the live strategy,
    written from the recipe in plain floats, gets the same answers on the
    seeded market to within the fixture's tolerance."""
    tolerance = float(fixture(SYNTHETIC)["tolerance"])
    for symbol, now, want in golden_ticks(SYNTHETIC):
        got = ref.evaluate_one(symbol, served_rows(symbol, now), now)
        assert got["side"] == want["side"], (symbol, want["t"])
        assert got["bar_ts"] == want["bar_ts"]
        assert got["trend"] == want["trend"]
        assert got["trend_mult"] == float(want["trend_mult"])
        for name, theirs in (("atr", want["atr"]), ("stop", want["stop"]),
                             ("close", want["close"]), ("atr_pct", want["atr_pct"])):
            assert got[name] == pytest.approx(float(theirs), rel=tolerance), (symbol, name)
        # The stop and the take-profit, before the live builder snaps them to the tick.
        tick = float(fixture(SYNTHETIC)["symbols"][symbol]["price_tick"])
        assert abs(got["stop_ref"] - float(want["stop_price"])) <= tick, (symbol, "stop")
        assert abs(got["take_profit_ref"] - float(want["tp_price"])) <= tick, (symbol, "tp")
    for symbol, probe in golden_probes(SYNTHETIC):
        now = probe["now_ms"]
        state = ref.entry_state(symbol, served_rows(symbol, now), now)
        assert f"entry_{state}" == probe["verdict"] or state == probe["verdict"], (symbol, probe)


# --- pin 1: the 4h trend factor ---------------------------------------------


def test_the_htf_multiplier_is_1_with_the_trend_and_half_against_it():
    """With the 4h EMA20/EMA50 trend an entry is sized 1.0; against it, 0.5.

    Read off the live code's own answers first, then required of the port on
    every recorded signal. Changing either constant in the recipe fails this
    test; the two tests below change them and watch it happen.
    """
    rows = [row for kind in (PUBLIC, SYNTHETIC) for _s, _now, row in signalled(kind)]
    with_trend = [row for row in rows if row["trend"] == row["side"]]
    against = [row for row in rows if row["trend"] != row["side"]]
    assert len(with_trend) > 100 and len(against) > 100, "both arms are in the fixtures"
    assert {D(row["trend_mult"]) for row in with_trend} == {D("1.0")}
    assert {D(row["trend_mult"]) for row in against} == {D("0.5")}
    assert recipe.TREND_MULT_WITH == D("1.0")
    assert recipe.TREND_MULT_AGAINST == D("0.5")
    assert multiplier_mismatches() == []


def test_changing_the_against_trend_multiplier_fails_the_pin(monkeypatch):
    monkeypatch.setattr(recipe, "TREND_MULT_AGAINST", D("0.6"))
    broken = multiplier_mismatches()
    assert broken, "0.6 against the trend went unnoticed"
    assert all("live 0.5" in line for line in broken), "only the against-trend rows moved"


def test_changing_the_with_trend_multiplier_fails_the_pin(monkeypatch):
    monkeypatch.setattr(recipe, "TREND_MULT_WITH", D("0.9"))
    broken = multiplier_mismatches()
    assert broken, "0.9 with the trend went unnoticed"
    assert all("live 1" in line for line in broken), "only the with-trend rows moved"


# --- pin 2: a flip older than 30 minutes is close-only ----------------------


def dated_probes() -> list[dict]:
    """Every moment the live engine dated a crypto flip, across both fixtures."""
    return [probe for kind in (PUBLIC, SYNTHETIC) for _symbol, probe in golden_probes(kind)
            if probe["age_ms"] is not None]


def test_a_flip_older_than_30_minutes_is_close_only_never_an_entry():
    """Age runs from the first 15m close of the new side. Up to and including
    30 minutes the live engine opens; one millisecond past it, it does not,
    and the port says the same at every recorded moment.

    Changing the 30 in the recipe fails this test; the two tests below change
    it and watch it happen.
    """
    probes = dated_probes()
    old = [p for p in probes if p["age_ms"] > THIRTY_MINUTES_MS]
    young = [p for p in probes if p["age_ms"] <= THIRTY_MINUTES_MS]
    assert len(old) > 20 and len(young) > 20, "both arms are in the fixtures"
    # What the live engine did: never an entry on an old flip, always on a young one.
    assert {p["verdict"] for p in old} == {CLOSE_ONLY_STALE_FLIP}
    assert {p["verdict"] for p in young} == {ENTRY_OPEN}
    # The line itself is in the fixture, from both sides.
    assert any(p["age_ms"] == THIRTY_MINUTES_MS for p in young), "exactly 30 minutes: an entry"
    assert any(p["age_ms"] == THIRTY_MINUTES_MS + 1 for p in old), "30 minutes and 1 ms: not one"
    assert recipe.STALE_FLIP_MAX_AGE_MINUTES == 30
    assert entry_window_mismatches() == []
    # And said outright for the old ones: the port never calls one an entry.
    for symbol, probe in golden_probes(PUBLIC):
        if probe["age_ms"] is not None and probe["age_ms"] > THIRTY_MINUTES_MS:
            c = view(PUBLIC, symbol, probe["now_ms"])
            state = entry_rule(symbol, history=c["1H"], quarter=c["15m"],
                               now_ms=probe["now_ms"], side=probe["side"]).state
            assert state == CLOSE_ONLY_STALE_FLIP, (symbol, probe)
            assert state != ENTRY_OPEN


def test_a_longer_flip_window_fails_the_pin(monkeypatch):
    """31 minutes: the flips the live engine refused at 30 minutes and 1 ms
    would be entries."""
    monkeypatch.setattr(recipe, "STALE_FLIP_MAX_AGE_MINUTES", 31)
    broken = entry_window_mismatches((PUBLIC,))
    assert broken, "a 31-minute window went unnoticed"
    assert any(f"'{ENTRY_OPEN}'" in line and f"'{CLOSE_ONLY_STALE_FLIP}'" in line
               for line in broken)


def test_a_shorter_flip_window_fails_the_pin(monkeypatch):
    """29 minutes: the flips the live engine opened at exactly 30 minutes
    would be refused."""
    monkeypatch.setattr(recipe, "STALE_FLIP_MAX_AGE_MINUTES", 29)
    broken = entry_window_mismatches((PUBLIC,))
    assert broken, "a 29-minute window went unnoticed"
    assert any(f"'{CLOSE_ONLY_STALE_FLIP}'" in line and f"'{ENTRY_OPEN}'" in line
               for line in broken)


# --- the other constants fail parity too ------------------------------------


def test_a_take_profit_at_4_atr_fails_parity(monkeypatch):
    """4 ATR is the other repository's older locked profile, and any multiple
    but the one the fixtures were recorded at fails the same way."""
    monkeypatch.setattr(recipe, "TP_ATR_MULT", D("4.0"))
    broken = level_mismatches()
    assert broken and all("take-profit" in line for line in broken)


def test_a_stop_at_2_atr_fails_parity(monkeypatch):
    monkeypatch.setattr(recipe, "STOP_ATR_MULT", D("2.0"))
    broken = level_mismatches()
    assert broken and all("stop" in line for line in broken)


def test_a_changed_kv_fails_parity(monkeypatch):
    monkeypatch.setattr(recipe, "KV", D("2.0"))
    assert signal_mismatches(PUBLIC, symbols=("BTCUSDT",), stride=24)


def test_a_changed_atr_period_fails_parity(monkeypatch):
    monkeypatch.setattr(recipe, "ATR_PERIOD", 10)
    assert signal_mismatches(PUBLIC, symbols=("BTCUSDT",), stride=24)


def test_crypto_on_another_bar_size_fails_parity(monkeypatch):
    """The other repository's README still says 90-minute crypto bars. Live
    reads 240. Two-hour bars give other numbers; 90-minute ones cannot even
    be built from the 1h candles the recipe reads."""
    monkeypatch.setattr(recipe, "CRYPTO_BAR_MINUTES", 120)
    assert signal_mismatches(PUBLIC, symbols=("BTCUSDT",), stride=24)
    monkeypatch.setattr(recipe, "CRYPTO_BAR_MINUTES", 90)
    with pytest.raises(ValueError, match="multiple"):
        signal_mismatches(PUBLIC, symbols=("BTCUSDT",), stride=24)


def test_crypto_on_closed_bars_only_fails_parity(monkeypatch):
    """Intrabar is part of the recipe: the forming 4h bar counts."""
    monkeypatch.setattr(recipe, "CRYPTO_EVALUATION", recipe.BAR_CLOSE)
    assert signal_mismatches(PUBLIC, symbols=("BTCUSDT",), stride=6)


def test_a_changed_trend_average_fails_parity(monkeypatch):
    monkeypatch.setattr(recipe, "TREND_EMA_FAST", 50)
    monkeypatch.setattr(recipe, "TREND_EMA_SLOW", 20)
    broken = signal_mismatches(PUBLIC, symbols=("BTCUSDT",), stride=24)
    assert broken and all(" trend: " in line for line in broken)

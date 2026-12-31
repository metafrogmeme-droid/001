"""v2.1 signal rules: the recipe, the trend factor, the levels, and who may open.

``bot/core/v21/signal.py`` is the port of runeclaw-bitget-bot's
``strategy.py`` and ``stale_flip.py`` (at ``93d6c5dd``), with the two entry
rules the live engine applies around them (``risk.stale_flip`` and
``risk.non_crypto_close_only``). It reads candles and returns facts. It builds
no order.

The candle paths are hand-shaped (``tests/v21_reference.py``): a gentle
uptrend that a single crash candle flips short at a 15m close the test knows,
so every age below is counted from a time written in the test and not from one
the code under test reported.
"""
from __future__ import annotations

import ast
import re
from decimal import Decimal
from pathlib import Path

import pytest

from bot.core.v21 import cards, manual, recipe
from bot.core.v21.bars import candles_from_rows
from bot.core.v21.signal import (
    CLOSE_ONLY_NON_CRYPTO,
    CLOSE_ONLY_STALE_FLIP,
    ENTRY_OPEN,
    ENTRY_OPEN_AGE_UNKNOWN,
    entry_rule,
    evaluate_symbol,
    exit_levels,
    first_flip_close_ms,
    trend_multiplier,
)
from tests import v21_reference as ref

D = Decimal


def plain(value: Decimal) -> str:
    """``6.0`` as a card writes it: ``6``."""
    return format(value.normalize(), "f")


MIN = recipe.MINUTE_MS
REPO = Path(__file__).resolve().parent.parent
#: The take-profit the recipes stated until 30 Dec 2026, in any spelling.
STALE_TP = re.compile(r"(?<![\d.])5(?:\.0)?\s?[x\u00d7]?\s?ATR")
CHECK_MS = recipe.CHECK_MS

#: The 18 pairs the live bot trades (2 Dec 2026).
LIVE_CRYPTO = {
    "BTC", "ETH", "SOL", "BNB", "AVAX", "LINK", "DOT", "ARB", "UNI",
    "WIF", "APT", "ADA", "NEAR", "SUI", "HYPE", "ENA", "ONDO", "ZEC",
}

# --- the shaped market ------------------------------------------------------
#
# 1700 candles of uptrend (107 signal bars, 106 closed 4h bars: enough for the
# UT Bot's 70 and the trend's 100), then one candle that falls 2.00 and flips
# the UT Bot short, then a slow drift lower that keeps it short, then one
# candle that jumps 4.00 and flips it long again.

UPTREND = ref.uptrend(1700)
CRASH = [*UPTREND, round(UPTREND[-1] - 2.0, 2)]
DRIFT = [*CRASH, *(round(CRASH[-1] - 0.05 * (i + 1), 2) for i in range(8))]
RECOVERY = [*DRIFT, round(DRIFT[-1] + 4.0, 2)]

#: The close of the last uptrend candle, the crash candle and the recovery one.
T_UP = ref.close_time(UPTREND)
T_CRASH = ref.close_time(CRASH)
T_RECOVERY = ref.close_time(RECOVERY)


def served(symbol: str, closes: list[float], now: int) -> dict:
    """The rows the venue would serve for ``symbol`` at ``now``."""
    return ref.served(symbol, ref.expand(ref.path_rows(closes), now))


def candles(symbol: str, closes: list[float], now: int) -> dict:
    return {key: candles_from_rows(rows) for key, rows in served(symbol, closes, now).items()}


def view_at(symbol: str, closes: list[float], now: int):
    c = candles(symbol, closes, now)
    return evaluate_symbol(symbol, history=c["1H"], quarter=c["15m"],
                           trend_candles=c["4H"], now_ms=now)


def entry_at(symbol: str, closes: list[float], now: int, side: str):
    c = candles(symbol, closes, now)
    return entry_rule(symbol, history=c["1H"], quarter=c["15m"], now_ms=now, side=side)


# --- the recipe -------------------------------------------------------------


def test_the_board_lists_the_pairs_in_the_order_it_is_read():
    """BTC first. The order is the board's, and it decides which rows a
    visitor is shown as the sample, so it is written down and not inherited."""
    assert [s.removesuffix("USDT") for s in recipe.CRYPTO_SYMBOLS] == [
        "BTC", "ETH", "SOL", "BNB", "AVAX", "LINK", "DOT", "ARB", "UNI",
        "WIF", "APT", "ADA", "NEAR", "SUI", "HYPE", "ENA", "ONDO", "ZEC"]
    assert recipe.universe() == (*recipe.CRYPTO_SYMBOLS, *recipe.NON_CRYPTO_SYMBOLS)


def test_the_recipe_is_the_one_that_runs_live():
    """The live recipe as of 2 Dec 2026, 17:49 CET, confirmed against live on
    5 Dec. The other repo's README and locked profile still describe 90-minute
    crypto bars and a take-profit at 4 ATR; that is older than what runs."""
    assert {s.removesuffix("USDT") for s in recipe.CRYPTO_SYMBOLS} == LIVE_CRYPTO
    assert len(recipe.CRYPTO_SYMBOLS) == len(set(recipe.CRYPTO_SYMBOLS)) == 18
    assert all(s.endswith("USDT") for s in (*recipe.CRYPTO_SYMBOLS, *recipe.NON_CRYPTO_SYMBOLS))
    assert not set(recipe.CRYPTO_SYMBOLS) & set(recipe.NON_CRYPTO_SYMBOLS)

    assert recipe.KV == D("1.0")
    assert recipe.ATR_PERIOD == 14
    assert (recipe.TREND_EMA_FAST, recipe.TREND_EMA_SLOW) == (20, 50)
    assert recipe.TREND_MULT_WITH == D("1.0")
    assert recipe.TREND_MULT_AGAINST == D("0.5")
    assert recipe.STOP_ATR_MULT == D("3.0")
    # The take-profit multiple is written once, in the recipe. Two things hold
    # it there without repeating the figure: /v21 help states it (its text is
    # pinned by hash), and the parity fixtures were recorded at it.
    assert f"at {plain(recipe.TP_ATR_MULT)}\u00d7 ATR" in manual.HELP_TEXT
    assert recipe.TP_FRACTION == D("0.5")
    assert recipe.STALE_FLIP_MAX_AGE_MINUTES == 30


def test_crypto_reads_4h_bars_with_the_forming_bar_and_non_crypto_closed_2h_bars():
    for symbol in recipe.CRYPTO_SYMBOLS:
        rule = recipe.rule_for(symbol)
        assert (rule.tier, rule.bar_minutes, rule.evaluation) == (
            recipe.TIER_CRYPTO, 240, recipe.INTRABAR), symbol
        assert rule.bar_ms == 240 * MIN
    for symbol in recipe.NON_CRYPTO_SYMBOLS:
        rule = recipe.rule_for(symbol)
        assert (rule.tier, rule.bar_minutes, rule.evaluation) == (
            recipe.TIER_NON_CRYPTO, 120, recipe.BAR_CLOSE), symbol
        assert rule.bar_ms == 120 * MIN
    with pytest.raises(KeyError):
        recipe.rule_for("DOGEUSDT")


def test_the_candle_requests_are_the_live_engines():
    """Closed bars come from 1h candles: ``warm-up x candles per bar`` plus one
    bar for the one still forming. 249 closed 4h bars is the most one
    1000-candle page gives. The trend reads 300 4h candles, the forming bar
    100 15m candles."""
    crypto, other = recipe.rule_for("BTCUSDT"), recipe.rule_for("XAUUSDT")
    assert recipe.WARMUP_BARS == 249
    assert (crypto.history_ms, other.history_ms) == (recipe.HOUR_MS, recipe.HOUR_MS)
    assert (crypto.history_timeframe, other.history_timeframe) == ("1h", "1h")
    assert crypto.history_limit == 249 * 4 + 4 == 1000
    assert other.history_limit == 249 * 2 + 2 == 500
    assert recipe.QUARTER_LIMIT == 100
    assert recipe.TREND_CANDLE_LIMIT == 300
    assert recipe.TREND_MIN_BARS == 100
    # Ten ATR periods of warm-up, as the live config requires of itself.
    assert recipe.ATR_PERIOD * 10 <= recipe.WARMUP_BARS


def test_the_recipe_describes_itself_from_its_own_numbers(monkeypatch):
    """Cards and the website print these lines. They are built from the
    constants, so a line can never say 5 ATR while the code computes 4."""
    facts = recipe.describe_recipe()
    text = " ".join(facts["lines"])
    for needle in ("UT Bot", "kv 1.0", "ATR 14", "4h", "15m", "EMA20", "EMA50",
                   "1.0", "0.5", "3 ATR", f"{plain(recipe.TP_ATR_MULT)} ATR", "50%",
                   "30 minutes", "120m"):
        assert needle in text, needle
    assert "4 ATR" not in text and STALE_TP.search(text) is None
    assert facts["stop_atr_mult"] == "3.0"
    assert facts["tp_atr_mult"] == str(recipe.TP_ATR_MULT)
    was = f"{plain(recipe.TP_ATR_MULT)} ATR"
    assert facts["crypto"]["symbols"] == [s.removesuffix("USDT") for s in recipe.CRYPTO_SYMBOLS]
    assert facts["crypto"]["bar_minutes"] == 240
    assert facts["non_crypto"]["close_only"] is True

    monkeypatch.setattr(recipe, "TP_ATR_MULT", D("4.0"))
    monkeypatch.setattr(recipe, "STALE_FLIP_MAX_AGE_MINUTES", 45)
    changed = recipe.describe_recipe()
    changed_text = " ".join(changed["lines"])
    assert "4 ATR" in changed_text and was not in changed_text
    assert "45 minutes" in changed_text and "30 minutes" not in changed_text
    # The line, the fact and the label are one reading of one constant.
    assert changed["tp_atr_mult"] == "4.0" and changed["labels"]["tp_atr"] == "4"


def test_the_recipe_says_the_take_profit_live_places():
    """Live's rule export of 30 Dec 2026: a post-only limit take-profit for
    50% of the position, for the full position only when half is below the
    minimum, at the multiple /v21 help states. The recipe said 5 ATR until
    then, and from 31 Dec 2026 the levels are drawn at the same multiple."""
    facts = recipe.describe_recipe()
    multiple = plain(recipe.TP_ATR_MULT)
    said = [line for line in facts["lines"] if "ake-profit" in line]
    assert said == [
        f"Take-profit: a post-only limit for 50% of the position, {multiple} ATR from the "
        "entry (the full position if half is below the minimum)."]
    for text in ("\n".join(facts["lines"]), cards.render_recipe()):
        assert f"{multiple} ATR" in text
        assert STALE_TP.search(text) is None, STALE_TP.search(text)


def test_the_stale_take_profit_is_found_however_it_is_written():
    """Both arms of the check above: a bare "5 ATR" also sits inside "0.15 ATR"."""
    for stale in ("5 ATR", "5x ATR", "5\u00d7 ATR", "5.0 ATR", "5 x ATR", "at 5 ATR from"):
        assert STALE_TP.search(stale), stale
    for fine in ("0.15 ATR", "15 ATR", "2.5 ATR", "6 ATR", "ATR 14", "5 positions"):
        assert STALE_TP.search(fine) is None, fine


def test_the_words_and_the_levels_state_one_take_profit_multiple():
    """One constant. From 30 to 31 Dec 2026 the recipe's line stated live's
    6 ATR from a constant of its own while every level stayed at 5 ATR, so
    ``/v21 recipe`` and ``/v21 BTC`` disagreed. The line, the fact, the label,
    the reference levels and the order paths now read ``TP_ATR_MULT``, and no
    second multiple exists to drift from it."""
    multiple = recipe.TP_ATR_MULT
    facts = recipe.describe_recipe()
    assert D(facts["tp_atr_mult"]) == multiple
    assert facts["labels"]["tp_atr"] == plain(multiple)
    said = [line for line in facts["lines"] if "ake-profit" in line]
    assert len(said) == 1 and f", {plain(multiple)} ATR from the entry" in said[0]

    close, atr = D("100"), D("2")
    assert exit_levels("long", close, atr).take_profit == close + multiple * atr
    assert exit_levels("short", close, atr).take_profit == close - multiple * atr
    assert (exit_levels("long", close, atr).take_profit - close) / atr == D(
        facts["labels"]["tp_atr"]), "the level a card draws is the multiple its label states"

    assert not hasattr(recipe, "LIVE_TP_ATR_MULT")
    assert readers_of("LIVE_TP_ATR_MULT") == {}
    # Every reader of the one multiple. A new one is a new thing it prices or
    # says, and belongs in this list on purpose.
    assert readers_of("TP_ATR_MULT") == {
        "bot/core/v21/recipe.py": ["describe_recipe"],
        "bot/core/v21/signal.py": ["exit_levels"],
        # The 90m package's own constant of the same name: its words and its
        # chart's target line, no level of a row and no order.
        "bot/core/v21_90m/recipe.py": ["tp_r_multiple", "describe_recipe"],
        "bot/core/v21_open.py": ["levels", "card_text"],
        "bot/core/v21_trade/cards.py": ["_ticket_lines"],
        "bot/core/v21_trade/desk.py": ["_draw_entry"],
        "bot/core/v21_trade/orders.py": ["build_partial_tp_order"],
    }


def readers_of(name: str) -> dict[str, list[str]]:
    """Where ``bot/`` reads ``name``: each file, with the functions it is read
    in (``<module>`` outside any), by name, attribute or quoted name."""
    found: dict[str, list[str]] = {}
    for path in sorted((REPO / "bot").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            read = ((isinstance(node, ast.Name) and node.id == name
                     and isinstance(node.ctx, ast.Load))
                    or (isinstance(node, ast.Attribute) and node.attr == name)
                    or (isinstance(node, ast.Constant) and node.value == name))
            if not read:
                continue
            owner: ast.AST | None = node
            while owner is not None and not isinstance(
                    owner, ast.FunctionDef | ast.AsyncFunctionDef):
                owner = parent.get(owner)
            where = owner.name if owner is not None else "<module>"
            seen = found.setdefault(path.relative_to(REPO).as_posix(), [])
            if where not in seen:
                seen.append(where)
    return found


# --- one symbol, one tick ---------------------------------------------------


def test_a_symbol_is_read_from_closed_candles_into_a_side_an_atr_and_a_trend():
    now = T_UP + 15_000
    view = view_at("BTCUSDT", UPTREND, now)
    want = ref.evaluate_one("BTCUSDT", served("BTCUSDT", UPTREND, now), now)
    assert view.symbol == "BTCUSDT"
    assert view.fresh and view.ready
    assert view.bars == 107
    assert view.signal is not None
    assert view.signal.side == recipe.LONG == want["side"]
    assert view.bar_ts == view.signal.bar_ts == want["bar_ts"]
    assert view.signal.close == D("142.5")
    assert float(view.signal.atr) == pytest.approx(want["atr"], rel=1e-9)
    assert float(view.signal.stop) == pytest.approx(want["stop"], rel=1e-9)
    assert view.atr_pct == view.signal.atr / view.signal.close * 100
    assert view.trend == recipe.LONG == want["trend"]


def test_the_crash_candle_flips_the_signal_at_its_own_15m_close():
    before = view_at("BTCUSDT", UPTREND, T_UP + 15_000)
    after = view_at("BTCUSDT", CRASH, T_CRASH + 15_000)
    assert before.signal.side == recipe.LONG
    assert after.signal.side == recipe.SHORT
    assert after.signal.close == D(repr(CRASH[-1]))
    # Same 4h bar before and after: the flip happened inside the forming bar.
    assert before.bar_ts == after.bar_ts
    # The trend reads closed 4h bars only, so it has not turned.
    assert after.trend == recipe.LONG


def test_stale_or_short_data_gives_no_signal_rather_than_the_last_one():
    now = T_UP + 15_000
    c = candles("BTCUSDT", UPTREND, now)
    stale = evaluate_symbol("BTCUSDT", history=c["1H"], quarter=c["15m"][:-1],
                            trend_candles=c["4H"], now_ms=now)
    assert not stale.fresh
    assert stale.signal is None and stale.atr_pct is None
    assert stale.trend == recipe.LONG, "the trend is its own reading"

    # 69 closed 4h bars and the forming one make 70; one bar fewer is not enough.
    enough = evaluate_symbol("BTCUSDT", history=c["1H"][-(69 * 4 + 1):], quarter=c["15m"],
                             trend_candles=c["4H"], now_ms=now)
    short = evaluate_symbol("BTCUSDT", history=c["1H"][-(68 * 4 + 1):], quarter=c["15m"],
                            trend_candles=c["4H"], now_ms=now)
    assert (enough.bars, enough.ready, enough.signal is not None) == (70, True, True)
    assert (short.bars, short.fresh, short.ready, short.signal) == (69, True, False, None)

    no_trend = evaluate_symbol("BTCUSDT", history=c["1H"], quarter=c["15m"],
                               trend_candles=c["4H"][-50:], now_ms=now)
    assert no_trend.trend is None, "too few 4h bars: unknown, not long and not short"
    assert no_trend.signal is not None, "an unknown trend does not blank the signal"


def test_an_unlisted_symbol_is_refused():
    now = T_UP + 15_000
    c = candles("BTCUSDT", UPTREND, now)
    with pytest.raises(KeyError):
        evaluate_symbol("DOGEUSDT", history=c["1H"], quarter=c["15m"],
                        trend_candles=c["4H"], now_ms=now)


# --- the 4h trend factor ----------------------------------------------------


def test_the_factor_is_1_with_the_4h_trend_and_half_against_it():
    assert trend_multiplier(recipe.LONG, recipe.LONG) == D("1.0")
    assert trend_multiplier(recipe.SHORT, recipe.SHORT) == D("1.0")
    assert trend_multiplier(recipe.LONG, recipe.SHORT) == D("0.5")
    assert trend_multiplier(recipe.SHORT, recipe.LONG) == D("0.5")


def test_an_unknown_trend_is_sized_as_against_the_trend():
    """Live halves the entry when the 4h trend cannot be read. Unknown is not
    "with the trend"."""
    assert trend_multiplier(recipe.LONG, None) == D("0.5")
    assert trend_multiplier(recipe.SHORT, None) == D("0.5")


def test_the_factor_on_the_shaped_market_follows_the_side_of_the_flip():
    # The crash flips short while the 4h trend is still up: against it.
    short = view_at("BTCUSDT", CRASH, T_CRASH + 15_000)
    assert (short.signal.side, short.trend) == (recipe.SHORT, recipe.LONG)
    assert trend_multiplier(short.signal.side, short.trend) == D("0.5")
    # The recovery flips long again: with it.
    long_again = view_at("BTCUSDT", RECOVERY, T_RECOVERY + 15_000)
    assert (long_again.signal.side, long_again.trend) == (recipe.LONG, recipe.LONG)
    assert trend_multiplier(long_again.signal.side, long_again.trend) == D("1.0")


def test_the_factor_reads_the_recipe_when_it_is_asked(monkeypatch):
    monkeypatch.setattr(recipe, "TREND_MULT_AGAINST", D("0.25"))
    monkeypatch.setattr(recipe, "TREND_MULT_WITH", D("2"))
    assert trend_multiplier(recipe.LONG, recipe.SHORT) == D("0.25")
    assert trend_multiplier(recipe.LONG, recipe.LONG) == D("2")


# --- the stop and the take-profit -------------------------------------------


def test_the_stop_is_3_atr_and_the_take_profit_the_recipes_multiple_from_the_entry():
    reach = recipe.TP_ATR_MULT * D("2")
    long_levels = exit_levels(recipe.LONG, D("100"), D("2"))
    assert long_levels.stop == D("94")            # 100 - 3 x 2
    assert long_levels.take_profit == D("100") + reach
    short_levels = exit_levels(recipe.SHORT, D("100"), D("2"))
    assert short_levels.stop == D("106")          # 100 + 3 x 2
    assert short_levels.take_profit == D("100") - reach
    # The take-profit is the far level: beyond the stop's distance, the other way.
    assert reach > recipe.STOP_ATR_MULT * D("2")
    # 4 ATR, the older locked profile, would put the take-profit at 108 and 92,
    # and 5 ATR, the recipe until 30 Dec 2026, at 110 and 90.
    assert long_levels.take_profit not in (D("108"), D("110"))
    assert short_levels.take_profit not in (D("92"), D("90"))


def test_the_levels_use_the_decimals_they_are_given():
    levels = exit_levels(recipe.SHORT, D("0.4521"), D("0.0123"))
    assert levels.stop == D("0.4890")
    assert levels.take_profit == D("0.4521") - recipe.TP_ATR_MULT * D("0.0123")


def test_a_level_that_would_not_be_a_price_is_absent_not_zero_or_negative():
    """A short's take-profit below a close worth no more than the take-profit
    distance is not a price. Live refuses to build that order; the card shows
    no level."""
    atr = D("2")
    close = recipe.TP_ATR_MULT * atr                         # the distance exactly: 0
    short = exit_levels(recipe.SHORT, close, atr)
    assert short.take_profit is None
    assert short.stop == close + recipe.STOP_ATR_MULT * atr
    long_ = exit_levels(recipe.LONG, D("10"), D("4"))        # 10 - 3 x 4 = -2
    assert long_.stop is None
    assert long_.take_profit == D("10") + recipe.TP_ATR_MULT * D("4")
    # And the arm beside it: one tick more and both are prices again.
    assert exit_levels(recipe.SHORT, close + D("0.01"), atr).take_profit == D("0.01")


def test_levels_need_a_side_and_a_positive_atr():
    with pytest.raises(ValueError):
        exit_levels("sideways", D("100"), D("2"))
    with pytest.raises(ValueError):
        exit_levels(recipe.LONG, D("100"), D("0"))
    with pytest.raises(ValueError):
        exit_levels(recipe.LONG, D("0"), D("2"))


def test_the_levels_read_the_recipe_when_they_are_asked(monkeypatch):
    monkeypatch.setattr(recipe, "TP_ATR_MULT", D("4.0"))
    monkeypatch.setattr(recipe, "STOP_ATR_MULT", D("2.0"))
    levels = exit_levels(recipe.LONG, D("100"), D("2"))
    assert (levels.stop, levels.take_profit) == (D("96"), D("108"))
    # Both arms: a short's levels are computed on their own lines.
    short = exit_levels(recipe.SHORT, D("100"), D("2"))
    assert (short.stop, short.take_profit) == (D("104"), D("92"))


# --- a flip is an entry for 30 minutes --------------------------------------


def flip_close(symbol: str, closes: list[float], now: int, side: str):
    c = candles(symbol, closes, now)
    rule = recipe.rule_for(symbol)
    lookback = recipe.STALE_FLIP_MAX_AGE_MINUTES * MIN + max(rule.bar_ms, 2 * CHECK_MS)
    return first_flip_close_ms(history=c["1H"], quarter=c["15m"], rule=rule, now_ms=now,
                               new_side=side, lookback_ms=lookback)


@pytest.mark.parametrize("after_ms", [15_000, 15 * MIN + 15_000, 30 * MIN, 45 * MIN + 15_000,
                                      120 * MIN + 15_000])
def test_the_flip_is_dated_from_the_first_15m_close_of_the_new_side(after_ms):
    now = T_CRASH + after_ms
    assert flip_close("BTCUSDT", DRIFT, now, recipe.SHORT) == T_CRASH
    assert ref.first_flip_close("BTCUSDT", served("BTCUSDT", DRIFT, now), now) == T_CRASH


def test_a_flip_up_to_30_minutes_old_is_an_entry():
    for after_ms in (15_000, 15 * MIN + 15_000, 29 * MIN + 59_999, 30 * MIN):
        now = T_CRASH + after_ms
        entry = entry_at("BTCUSDT", DRIFT, now, recipe.SHORT)
        assert entry.state == ENTRY_OPEN, after_ms
        assert entry.first_close_ms == T_CRASH
        assert entry.age_ms == after_ms
        assert entry.open_until_ms == T_CRASH + 30 * MIN
        assert not entry.age_is_floor
        assert ref.entry_state("BTCUSDT", served("BTCUSDT", DRIFT, now), now) == "open"


def test_a_flip_older_than_30_minutes_is_close_only():
    """Exactly 30 minutes is still an entry (the test above); one millisecond
    more is not. Live closes the old side on a stale flip and opens nothing."""
    for after_ms in (30 * MIN + 1, 30 * MIN + 15_000, 45 * MIN + 15_000, 120 * MIN + 15_000):
        now = T_CRASH + after_ms
        entry = entry_at("BTCUSDT", DRIFT, now, recipe.SHORT)
        assert entry.state == CLOSE_ONLY_STALE_FLIP, after_ms
        assert entry.first_close_ms == T_CRASH
        assert entry.age_ms == after_ms
        assert entry.open_until_ms == T_CRASH + 30 * MIN
        assert ref.entry_state(
            "BTCUSDT", served("BTCUSDT", DRIFT, now), now) == "close_only_stale_flip"


def test_the_window_reads_the_recipe_when_it_is_asked(monkeypatch):
    now = T_CRASH + 40 * MIN
    assert entry_at("BTCUSDT", DRIFT, now, recipe.SHORT).state == CLOSE_ONLY_STALE_FLIP
    monkeypatch.setattr(recipe, "STALE_FLIP_MAX_AGE_MINUTES", 45)
    widened = entry_at("BTCUSDT", DRIFT, now, recipe.SHORT)
    assert widened.state == ENTRY_OPEN
    assert widened.open_until_ms == T_CRASH + 45 * MIN


def test_a_side_held_for_the_whole_lookback_is_at_least_that_old():
    """The walk back stops after 30 minutes plus one signal bar. A side that
    held all the way is "at least that old": a floor, said as one."""
    now = T_UP + 15_000
    newest_close = T_UP
    floor = newest_close - (30 + 240) * MIN
    assert flip_close("BTCUSDT", UPTREND, now, recipe.LONG) == floor
    entry = entry_at("BTCUSDT", UPTREND, now, recipe.LONG)
    assert entry.state == CLOSE_ONLY_STALE_FLIP
    assert entry.first_close_ms == floor
    assert entry.age_is_floor
    assert entry.age_ms == now - floor


def test_a_flip_whose_first_close_cannot_be_told_is_not_held_back():
    """Live fails open here: if it cannot date the flip it does not skip the
    open, and it logs that the age was unknown. The reading says so too; it is
    not reported as a fresh flip."""
    now = T_CRASH + 15_000
    # The side that is NOT showing has no first close.
    assert flip_close("BTCUSDT", CRASH, now, recipe.LONG) is None
    entry = entry_at("BTCUSDT", CRASH, now, recipe.LONG)
    assert entry.state == ENTRY_OPEN_AGE_UNKNOWN
    assert entry.first_close_ms is None
    assert entry.age_ms is None
    assert entry.open_until_ms is None
    # No candles at all: the same.
    empty = entry_rule("BTCUSDT", history=[], quarter=[], now_ms=now, side=recipe.SHORT)
    assert empty.state == ENTRY_OPEN_AGE_UNKNOWN


# --- non-crypto never opens -------------------------------------------------


@pytest.mark.parametrize("symbol", ["XAUUSDT", "NVDAUSDT", "NATGASUSDT"])
def test_non_crypto_is_close_only_however_fresh_the_flip(symbol):
    now = T_UP + 15_000
    view = view_at(symbol, UPTREND, now)
    assert view.signal is not None, "the signal itself is still read"
    assert view.signal.side == recipe.LONG
    entry = entry_at(symbol, UPTREND, now, view.signal.side)
    assert entry.state == CLOSE_ONLY_NON_CRYPTO
    assert entry.first_close_ms is None and entry.open_until_ms is None
    assert ref.entry_state(symbol, served(symbol, UPTREND, now), now) == "close_only_non_crypto"


def test_non_crypto_reads_closed_2h_bars_only():
    """The crash candle is inside a 2h bar that has not closed, so the
    non-crypto reading has not moved, where crypto's forming bar has."""
    now = T_CRASH + 15_000
    crypto = view_at("BTCUSDT", CRASH, now)
    other = view_at("XAUUSDT", CRASH, now)
    assert crypto.signal.side == recipe.SHORT
    assert other.signal.side == recipe.LONG
    assert other.bar_ts == now // (120 * MIN) * (120 * MIN) - 120 * MIN
    assert other.signal.close != D(repr(CRASH[-1]))


def test_a_crypto_flip_is_never_called_non_crypto():
    for after_ms in (15_000, 31 * MIN):
        entry = entry_at("BTCUSDT", DRIFT, T_CRASH + after_ms, recipe.SHORT)
        assert entry.state in (ENTRY_OPEN, CLOSE_ONLY_STALE_FLIP)
        assert entry.state != CLOSE_ONLY_NON_CRYPTO

"""The one reading of a scan card's entry, stop and targets.

Until 19 Dec 2026 the levels were written twice (`_build_scan_payload` for the
website and `_scan_batch` for Telegram): entry = price -/+ 0.3 ATR, stop =
2.5 ATR and target = 3 ATR from the PRICE. Measured from the entry that is a
2.2 ATR risk and a 3.3 ATR reward, so every card on every market read R:R 1.5
and the reward/risk gate had nothing to tell apart.

`bot/core/scan_levels.py::scan_levels` is the one reading now:

* entry: a pullback of ``entry_offset_atr`` ATRs (0.15);
* stop: the TIGHTER of the swing extreme (last N closed 4h bars, ATR buffer
  beyond it) and the cap ``min(cap_atr x ATR, cap_pct % of the entry)``;
* first target: structure when it is far enough, otherwise an R multiple;
* R:R: read off those levels.
"""

from __future__ import annotations

import dataclasses

import pytest

from bot.config import ScanSetupConfig
from bot.core.scan_levels import (
    SL_CAP_ATR,
    SL_CAP_PCT,
    SL_SWING,
    TP_R_MULTIPLE,
    TP_STRUCTURE,
    scan_levels,
)

CFG = ScanSetupConfig()


def _cfg(**over) -> ScanSetupConfig:
    return dataclasses.replace(CFG, **over)


def _flat(n: int, value: float) -> list[float]:
    return [value] * n


class TestEntry:
    def test_a_long_rests_the_offset_below_the_price(self):
        lv = scan_levels("LONG", 100.0, 2.0, cfg=CFG)
        assert lv.entry == pytest.approx(100.0 - 0.15 * 2.0)
        assert lv.offset_atr == 0.15

    def test_a_short_rests_the_offset_above_the_price(self):
        lv = scan_levels("SHORT", 100.0, 2.0, cfg=CFG)
        assert lv.entry == pytest.approx(100.0 + 0.15 * 2.0)

    def test_the_offset_is_the_configured_one(self):
        lv = scan_levels("LONG", 100.0, 2.0, cfg=_cfg(entry_offset_atr=0.30))
        assert lv.entry == pytest.approx(99.4)
        assert lv.offset_atr == 0.30

    def test_the_default_offset_is_not_the_old_literal(self):
        assert CFG.entry_offset_atr == 0.15


class TestStop:
    def test_no_bars_means_the_cap_and_the_basis_says_which(self):
        # ATR 0.5 on a price of 100: 3 ATR = 1.5, 2% of the entry ~ 2.0.
        lv = scan_levels("LONG", 100.0, 0.5, cfg=CFG)
        assert lv.sl_basis == SL_CAP_ATR
        assert lv.entry - lv.stop == pytest.approx(1.5)

    def test_the_percent_cap_binds_when_three_atr_is_wider(self):
        # ATR 2 on a price of 100: 3 ATR = 6, 2% of the entry (99.7) = 1.994.
        lv = scan_levels("LONG", 100.0, 2.0, cfg=CFG)
        assert lv.sl_basis == SL_CAP_PCT
        assert lv.entry - lv.stop == pytest.approx(0.02 * lv.entry)
        assert lv.stop_pct == pytest.approx(2.0)

    def test_the_stop_never_exceeds_two_percent_of_the_entry(self):
        for atr in (0.05, 0.5, 1.0, 3.0, 9.0):
            for side in ("LONG", "SHORT"):
                lv = scan_levels(side, 100.0, atr, cfg=CFG)
                assert lv.stop_pct <= 2.0 + 1e-9, (side, atr, lv)
                assert abs(lv.entry - lv.stop) <= 3.0 * atr + 1e-9, (side, atr, lv)

    def test_a_long_takes_the_swing_low_when_it_is_tighter_than_the_cap(self):
        # ATR 0.5: entry 99.925, cap 1.5 below it (98.425). The swing low of
        # the window is 99.3, buffered by 0.25 ATR to 99.175: tighter.
        lows = _flat(40, 97.0)[:-10] + [99.5, 99.4, 99.3, 99.6, 99.7, 99.5, 99.6, 99.8, 99.7, 99.9]
        highs = [x + 0.6 for x in lows]
        lv = scan_levels("LONG", 100.0, 0.5, highs=highs, lows=lows, cfg=CFG)
        assert lv.sl_basis == SL_SWING
        assert lv.stop == pytest.approx(99.3 - 0.25 * 0.5)

    def test_a_long_ignores_a_low_outside_the_window(self):
        # 97.0 is eleven or more bars back, so it is not this window's swing.
        lows = _flat(30, 97.0) + _flat(10, 99.3)
        lv = scan_levels("LONG", 100.0, 0.5, highs=[x + 0.6 for x in lows], lows=lows, cfg=CFG)
        assert lv.stop == pytest.approx(99.3 - 0.125)

    def test_a_swing_wider_than_the_cap_is_capped(self):
        lows = _flat(40, 90.0)
        lv = scan_levels("LONG", 100.0, 0.5, highs=_flat(40, 101.0), lows=lows, cfg=CFG)
        assert lv.sl_basis == SL_CAP_ATR
        assert lv.entry - lv.stop == pytest.approx(1.5)

    def test_a_swing_closer_than_the_minimum_is_not_a_stop(self):
        # The window's low sits 0.05 below the entry: inside one bar's noise.
        lows = _flat(40, 99.9)
        lv = scan_levels("LONG", 100.0, 0.5, highs=_flat(40, 100.5), lows=lows, cfg=CFG)
        assert lv.sl_basis == SL_CAP_ATR

    def test_a_short_takes_the_swing_high(self):
        highs = _flat(30, 103.0) + [100.5, 100.6, 100.7, 100.4, 100.3, 100.5, 100.4, 100.2, 100.3, 100.1]
        lows = [x - 0.6 for x in highs]
        lv = scan_levels("SHORT", 100.0, 0.5, highs=highs, lows=lows, cfg=CFG)
        assert lv.sl_basis == SL_SWING
        assert lv.stop == pytest.approx(100.7 + 0.125)
        assert lv.stop > lv.entry

    def test_the_sides_are_right_for_both_directions(self):
        long_ = scan_levels("LONG", 100.0, 1.0, cfg=CFG)
        short = scan_levels("SHORT", 100.0, 1.0, cfg=CFG)
        assert long_.stop < long_.entry < long_.tp1 < long_.tp2
        assert short.tp2 < short.tp1 < short.entry < short.stop


class TestTargets:
    def test_with_no_structure_the_target_is_the_r_multiple(self):
        lv = scan_levels("LONG", 100.0, 0.5, cfg=CFG)
        risk = lv.entry - lv.stop
        assert lv.tp_basis == TP_R_MULTIPLE
        assert lv.tp1 - lv.entry == pytest.approx(2.0 * risk)
        assert lv.tp2 - lv.entry == pytest.approx(3.0 * risk)

    def test_structure_far_enough_away_is_the_target(self):
        lows = _flat(40, 97.0)
        highs = _flat(20, 110.0) + _flat(20, 104.0)     # window high: 104
        lv = scan_levels("LONG", 100.0, 0.5, highs=highs, lows=lows, cfg=CFG)
        assert lv.tp_basis == TP_STRUCTURE
        assert lv.tp1 == pytest.approx(104.0)
        assert lv.tp2 > lv.tp1

    def test_structure_too_close_falls_back_to_the_r_multiple(self):
        lows = _flat(40, 97.0)
        highs = _flat(40, 100.4)        # 0.475 above the entry, risk is 1.5
        lv = scan_levels("LONG", 100.0, 0.5, highs=highs, lows=lows, cfg=CFG)
        assert lv.tp_basis == TP_R_MULTIPLE

    def test_a_short_reads_the_window_low_as_structure(self):
        highs = _flat(40, 103.0)
        lows = _flat(20, 90.0) + _flat(20, 96.0)
        lv = scan_levels("SHORT", 100.0, 0.5, highs=highs, lows=lows, cfg=CFG)
        assert lv.tp_basis == TP_STRUCTURE
        assert lv.tp1 == pytest.approx(96.0)
        assert lv.tp2 < lv.tp1


class TestRewardRisk:
    def test_rr_is_read_off_the_levels(self):
        lv = scan_levels("LONG", 100.0, 0.5, cfg=CFG)
        assert lv.rr == pytest.approx((lv.tp1 - lv.entry) / (lv.entry - lv.stop))

    def test_cards_no_longer_share_one_ratio(self):
        """The old levels gave 3.3 / 2.2 = 1.5 on every row. Three markets
        with different structure now read three ratios."""
        rows = [
            # swing stop, structure target
            dict(highs=_flat(20, 110.0) + _flat(20, 104.0), lows=_flat(30, 97.0) + _flat(10, 99.3)),
            # cap stop, structure target
            dict(highs=_flat(40, 103.0), lows=_flat(40, 90.0)),
            # cap stop, no structure in reach
            dict(highs=_flat(40, 100.4), lows=_flat(40, 90.0)),
        ]
        ratios = {round(scan_levels("LONG", 100.0, 0.5, cfg=CFG, **r).rr, 2) for r in rows}
        assert len(ratios) == 3, ratios
        assert 1.5 not in ratios

    def test_the_old_formula_did_give_one_ratio(self):
        """The control: the levels this replaces, at any price and ATR."""
        for price, atr in ((100.0, 0.5), (0.0123, 0.0004), (63000.0, 900.0)):
            entry, stop, tp = price - 0.3 * atr, price - 2.5 * atr, price + 3.0 * atr
            assert (tp - entry) / (entry - stop) == pytest.approx(1.5)

    def test_every_card_clears_the_swing_reward_risk_minimum(self):
        from bot.config import CONFIG
        floor = CONFIG.strategy_types.get_min_rr("swing")
        for kw in (dict(), dict(highs=_flat(40, 100.4), lows=_flat(40, 99.0))):
            for side in ("LONG", "SHORT"):
                assert scan_levels(side, 100.0, 0.5, cfg=CFG, **kw).rr >= floor


class TestUnreadable:
    @pytest.mark.parametrize("direction", ["", "NEUTRAL", None, "long"])
    def test_no_side_no_levels(self, direction):
        assert scan_levels(direction, 100.0, 1.0, cfg=CFG) is None

    @pytest.mark.parametrize("price,atr", [
        (None, 1.0), (100.0, None), (0.0, 1.0), (100.0, 0.0), (-1.0, 1.0),
        (float("nan"), 1.0), (100.0, float("inf")), (True, 1.0), ("100", 1.0)])
    def test_an_unread_price_or_atr_gives_no_levels(self, price, atr):
        assert scan_levels("LONG", price, atr, cfg=CFG) is None

    def test_a_null_in_the_bars_is_bars_nobody_read(self):
        """A window with an unread low falls back to the cap; it does not
        read the null as a level."""
        lows = _flat(9, 99.3) + [None]
        lv = scan_levels("LONG", 100.0, 0.5, highs=_flat(10, 101.0), lows=lows, cfg=CFG)
        assert lv.sl_basis == SL_CAP_ATR
        assert lv.tp_basis == TP_R_MULTIPLE

    def test_an_offset_that_would_cross_zero_gives_no_levels(self):
        assert scan_levels("LONG", 0.001, 1.0, cfg=_cfg(entry_offset_atr=1.0)) is None


class TestSubCentPrecision:
    def test_a_sub_cent_market_keeps_its_digits(self):
        lv = scan_levels("LONG", 0.00001234, 0.0000004, cfg=CFG)
        assert lv is not None
        assert lv.stop < lv.entry < lv.tp1
        assert lv.entry != lv.stop

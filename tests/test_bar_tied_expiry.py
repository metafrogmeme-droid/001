"""A scanner limit expires on a bar close: the boundaries of that rule.

The limit rests until the close of the first full 4h bar that opens at or
after the signal (`bot/core/bar_expiry.py`). It replaced a 4h wall-clock
window in two places: the shadow ledger's fill window and the paper book's
resting limit for a scan card's idea.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from bot.core.bar_expiry import (
    BAR_TIED,
    SCAN_BAR_SEC,
    bar_tied_expiry_ts,
    bar_tied_horizon_sec,
)


def _ts(hh: int, mm: int = 0, ss: int = 0) -> float:
    return datetime(2026, 12, 19, hh, mm, ss, tzinfo=timezone.utc).timestamp()


class TestTheRule:
    def test_mid_bar_rests_through_the_next_full_bar(self):
        # 09:30 sits in 08:00-12:00; the next full bar is 12:00-16:00.
        assert bar_tied_expiry_ts(_ts(9, 30)) == _ts(16)

    def test_exactly_on_a_bar_open_the_opening_bar_is_the_full_bar(self):
        assert bar_tied_expiry_ts(_ts(12)) == _ts(16)

    def test_one_second_before_a_close_still_gets_a_whole_bar(self):
        assert bar_tied_expiry_ts(_ts(11, 59, 59)) == _ts(16)

    def test_one_second_after_an_open_waits_for_the_bar_after(self):
        assert bar_tied_expiry_ts(_ts(12, 0, 1)) == _ts(20)

    def test_it_crosses_midnight(self):
        nxt = datetime(2026, 12, 20, 4, tzinfo=timezone.utc).timestamp()
        assert bar_tied_expiry_ts(_ts(21, 15)) == nxt

    @pytest.mark.parametrize("hh,mm,ss", [(0, 0, 0), (0, 0, 1), (3, 59, 59), (7, 13, 5),
                                          (12, 0, 0), (15, 59, 59), (23, 59, 59)])
    def test_the_window_is_at_least_one_bar_and_under_two(self, hh, mm, ss):
        horizon = bar_tied_horizon_sec(_ts(hh, mm, ss))
        assert SCAN_BAR_SEC <= horizon < 2 * SCAN_BAR_SEC

    @pytest.mark.parametrize("hh,mm", [(0, 0), (5, 40), (11, 59), (12, 0), (18, 1)])
    def test_the_deadline_is_always_a_bar_close(self, hh, mm):
        assert bar_tied_expiry_ts(_ts(hh, mm)) % SCAN_BAR_SEC == 0

    def test_it_is_not_the_wall_clock_window(self):
        """Mutation guard: `signal + 4h` passes none of the cases above but
        the on-the-open one, so this names the difference outright."""
        assert bar_tied_expiry_ts(_ts(9, 30)) != _ts(9, 30) + SCAN_BAR_SEC

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0])
    def test_a_signal_without_a_time_is_refused(self, bad):
        with pytest.raises(ValueError):
            bar_tied_expiry_ts(bad)

    def test_a_bar_without_a_length_is_refused(self):
        with pytest.raises(ValueError):
            bar_tied_expiry_ts(_ts(9), 0)


class _Idea:
    def __init__(self, entry=99.0, sl=97.0, tp=103.0, direction="LONG", asset="SOL/USDT"):
        self.id = "idea-1"
        self.asset = asset
        self.entry_price, self.stop_loss, self.take_profit = entry, sl, tp
        self.direction = SimpleNamespace(value=direction)
        self.strategy_type = "swing"


@pytest.fixture
def book(tmp_path):
    from bot.core.shadow_book import ShadowBook
    return ShadowBook(state_file=str(tmp_path / "shadow.json"))


class TestTheShadowLedger:
    def test_a_new_row_carries_its_bar_tied_deadline(self, book):
        row = book.record_rejection(_Idea(), ["TAKER_3BAR: x"], "x",
                                    ref_price=100.0, now_ts=_ts(9, 30))
        assert row["expires_ts"] == _ts(16)
        assert row["expiry_basis"] == BAR_TIED

    def test_it_is_still_pending_past_four_wall_clock_hours(self, book):
        """09:30 + 4h is 13:30. The old window ended there; the bar-tied one
        runs to 16:00."""
        book.record_rejection(_Idea(), ["G: x"], "x", ref_price=100.0, now_ts=_ts(9, 30))
        book.update({}, now_ts=_ts(13, 31))
        assert book.counts() == {"pending": 1}

    def test_it_fills_between_the_old_window_and_the_bar_close(self, book):
        book.record_rejection(_Idea(), ["G: x"], "x", ref_price=100.0, now_ts=_ts(9, 30))
        book.update({"SOL/USDT:USDT": {"last": 98.9}}, now_ts=_ts(15, 0))
        assert book.counts() == {"open": 1}

    def test_it_is_never_filled_once_the_bar_has_closed(self, book):
        book.record_rejection(_Idea(), ["G: x"], "x", ref_price=100.0, now_ts=_ts(9, 30))
        book.update({"SOL/USDT:USDT": {"last": 100.5}}, now_ts=_ts(15, 59, 59))
        assert book.counts() == {"pending": 1}
        book.update({"SOL/USDT:USDT": {"last": 98.0}}, now_ts=_ts(16, 0, 1))
        assert book.counts() == {"never_filled": 1}

    def test_a_row_written_before_this_keeps_the_window_it_was_recorded_under(self, book):
        """The 300 rows pending on disk on 19 Dec 2026 carry no deadline.
        They expire on the 4h wall clock they were recorded with."""
        from bot.core.shadow_book import FILL_WINDOW_SEC
        row = book.record_rejection(_Idea(), ["G: x"], "x", ref_price=100.0, now_ts=_ts(9, 30))
        del row["expires_ts"]
        del row["expiry_basis"]
        book.update({}, now_ts=_ts(9, 30) + FILL_WINDOW_SEC - 1)
        assert book.counts() == {"pending": 1}
        book.update({}, now_ts=_ts(9, 30) + FILL_WINDOW_SEC + 1)
        assert book.counts() == {"never_filled": 1}

    def test_an_unreadable_deadline_falls_back_to_the_wall_clock(self, book):
        from bot.core.shadow_book import FILL_WINDOW_SEC
        row = book.record_rejection(_Idea(), ["G: x"], "x", ref_price=100.0, now_ts=_ts(9, 30))
        row["expires_ts"] = "soon"
        book.update({}, now_ts=_ts(9, 30) + FILL_WINDOW_SEC + 1)
        assert book.counts() == {"never_filled": 1}

    def test_with_the_flag_off_a_row_carries_no_deadline(self, book, monkeypatch):
        import dataclasses

        import bot.core.shadow_book as sb
        from bot.config import CONFIG
        monkeypatch.setattr(sb, "_scan_cfg",
                            lambda: dataclasses.replace(CONFIG.scan, limit_expiry_bar_tied=False))
        row = book.record_rejection(_Idea(), ["G: x"], "x", ref_price=100.0, now_ts=_ts(9, 30))
        assert "expires_ts" not in row and "expiry_basis" not in row


class TestThePaperLimit:
    def _idea(self, source):
        return SimpleNamespace(source=source)

    def test_a_scan_cards_limit_rests_to_the_bar_close(self):
        from bot.core.paper_limits import paper_limit_horizon
        got = paper_limit_horizon(self._idea("scan_skill"), wall_clock=14400, now=_ts(9, 30))
        assert got == _ts(16) - _ts(9, 30)

    @pytest.mark.parametrize("source", ["analyzer", "manual", "", None, "engine"])
    def test_every_other_idea_keeps_lives_own_horizon(self, source):
        """Paper rests an engine idea and a typed ticket the way live does
        (`bot/core/paper_limits.py`); only a scan card's limit is bar-tied."""
        from bot.core.paper_limits import paper_limit_horizon
        assert paper_limit_horizon(self._idea(source), wall_clock=14400, now=_ts(9, 30)) == 14400
        assert paper_limit_horizon(self._idea(source), wall_clock=86400, now=_ts(9, 30)) == 86400

    def test_with_the_flag_off_a_scan_card_keeps_the_wall_clock(self, monkeypatch):
        import dataclasses

        import bot.core.paper_limits as pl
        from bot.config import CONFIG
        monkeypatch.setattr(pl, "_scan_cfg",
                            lambda: dataclasses.replace(CONFIG.scan, limit_expiry_bar_tied=False))
        assert pl.paper_limit_horizon(self._idea("scan_skill"), wall_clock=14400,
                                      now=_ts(9, 30)) == 14400

    def test_the_paper_confirm_asks_this_and_live_does_not(self):
        """The paper branch of the confirm reads its horizon through
        `paper_limit_horizon`; the live executor never names it."""
        from pathlib import Path

        from tests.source_scan import code_only
        root = Path(__file__).resolve().parents[1]
        engine = code_only((root / "bot/core/engine.py").read_text(encoding="utf-8"))
        assert engine.count("paper_limit_horizon(") == 1
        live = code_only((root / "bot/core/live_executor.py").read_text(encoding="utf-8"))
        assert "paper_limit_horizon" not in live
        assert "bar_expiry" not in live

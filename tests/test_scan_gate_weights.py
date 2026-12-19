"""The PAPER gate weighs a scan card's idea its own way; nothing else moves.

`bot/risk/scan_gate_scope.py` changes how four gates read ONE kind of
evaluation: a paper evaluation (``live_mode=False``) of an idea a scan card
built (``source == "scan_skill"``). Every test here drives the real
`RiskEngine.evaluate` and asserts both arms: what the scope does, and that
the same idea on a live evaluation, or an engine idea on a paper one, reads
the house lines unchanged.
"""
from __future__ import annotations

import dataclasses
import os
import tempfile
from collections import deque
from datetime import datetime, timedelta

import pytest

from bot.compat import UTC
from bot.config import CONFIG
from bot.core.order_flow import OrderFlowAnalyzer, OrderFlowConfig, OrderFlowSignal
from bot.risk import scan_gate_scope as scope
from bot.risk.portfolio import PortfolioTracker
from bot.risk.risk_engine import RiskEngine
from bot.utils.models import Direction, TradeIdea

SYM = "SOL/USDT"


def _engine(order_flow: bool = True) -> RiskEngine:
    state = os.path.join(tempfile.mkdtemp(prefix="rc-scanscope-"), "risk_state.json")
    eng = RiskEngine(PortfolioTracker(initial_balance=10_000.0), state_file=state)
    if order_flow:
        eng.set_order_flow_analyzer(OrderFlowAnalyzer(OrderFlowConfig()))
    return eng


def _idea(source="scan_skill", confidence=0.57, direction=Direction.LONG,
          trend="bullish", **kw) -> TradeIdea:
    long = direction == Direction.LONG
    return TradeIdea(
        asset=SYM, direction=direction, entry_price=100.0,
        stop_loss=98.0 if long else 102.0, take_profit=104.0 if long else 96.0,
        confidence=confidence, reasoning="scan gate test", source=source,
        order_type="limit",
        signals_used=[f"{scope.TREND_TAG}{trend}"] if trend else [],
        timestamp=datetime.now(UTC), **kw)


def _sig(bid_top=300_000.0, ask_top=100_000.0, spread_bps=1.0, book_ok=True, age_s=0):
    s = OrderFlowSignal(symbol=SYM)
    s.bid_depth_usd = s.bid_depth_top_usd = bid_top
    s.ask_depth_usd = s.ask_depth_top_usd = ask_top
    s.spread_bps = spread_bps
    if book_ok:
        s.components_ok = ["book"]
    s.timestamp = datetime.now(UTC) - timedelta(seconds=age_s)
    return s


def _taker(eng: RiskEngine, ratios) -> None:
    """Seed three closed taker bars, spaced as the time-aware gate wants."""
    import time as _t
    now = _t.time()
    eng._order_flow._taker_bar_ratios[SYM] = deque(
        [(now - 600 * (len(ratios) - i), r) for i, r in enumerate(ratios)], maxlen=10)


def _lines(chk, gate):
    return ([p for p in chk.checks_passed if p.startswith(gate + ":")],
            [f for f in chk.checks_failed if f.startswith(gate + ":")])


@pytest.fixture
def scan_cfg():
    """Swap fields on `CONFIG.scan` for one test (both are frozen dataclasses,
    so the swap goes through ``object.__setattr__`` and is put back)."""
    old = CONFIG.scan

    def _set(**kw):
        new_scan = dataclasses.replace(CONFIG.scan, **kw)
        object.__setattr__(CONFIG, "scan", new_scan)
        return new_scan

    yield _set
    object.__setattr__(CONFIG, "scan", old)


# ── scope ───────────────────────────────────────────────────────────────


def test_scope_is_a_paper_evaluation_of_a_scan_card_idea_and_nothing_else():
    assert scope.in_scope(_idea(), live_mode=False) is True
    assert scope.in_scope(_idea(), live_mode=True) is False
    # A value that is not exactly False is not a paper evaluation.
    for odd in (None, 0, "", "false"):
        assert scope.in_scope(_idea(), live_mode=odd) is False
    for other in ("analyzer", "scan", "manual", "", "deepscan"):
        assert scope.in_scope(_idea(source=other), live_mode=False) is False
    assert scope.tally_for(_idea(), live_mode=True) is None
    assert isinstance(scope.tally_for(_idea(), live_mode=False), scope.ScanGateTally)


def test_the_flag_off_puts_every_evaluation_back_on_the_house_gate(scan_cfg):
    scan_cfg(gate_reweight_enabled=False)
    assert scope.in_scope(_idea(), live_mode=False) is False
    chk = _engine().evaluate(_idea(confidence=0.57))
    _, failed = _lines(chk, "CONFIDENCE")
    assert failed == [f"CONFIDENCE: 0.57 < {CONFIG.risk.min_confidence} minimum"]


# ── CONFIDENCE: one floor, the strategy type's ──────────────────────────


def test_a_paper_scan_idea_is_held_to_its_strategy_floor_once():
    floor = CONFIG.strategy_types.get_min_confidence("swing")
    assert floor < 0.57 < CONFIG.risk.min_confidence, "fixture must sit between the two floors"
    chk = _engine().evaluate(_idea(confidence=0.57))
    passed, failed = _lines(chk, "CONFIDENCE")
    assert failed == [] and len(passed) == 1
    assert "strategy-type floor" in passed[0] and "0.57" in passed[0]


def test_under_the_strategy_floor_a_paper_scan_idea_is_still_refused():
    floor = CONFIG.strategy_types.get_min_confidence("swing")
    chk = _engine().evaluate(_idea(confidence=floor - 0.05))
    passed, failed = _lines(chk, "CONFIDENCE")
    assert passed == [] and len(failed) == 1 and "strategy-type floor" in failed[0]


def test_the_same_idea_on_a_live_evaluation_reads_the_house_floor():
    eng = _engine()
    chk = eng.evaluate(_idea(confidence=0.57), live_mode=True, live_equity=10_000.0,
                       live_book=(), live_open_count=0)
    passed, failed = _lines(chk, "CONFIDENCE")
    assert passed == []
    assert failed == [f"CONFIDENCE: 0.57 < {CONFIG.risk.min_confidence} minimum"]


def test_an_engine_idea_on_paper_reads_the_house_floor():
    chk = _engine().evaluate(_idea(source="analyzer", confidence=0.57))
    _, failed = _lines(chk, "CONFIDENCE")
    assert failed == [f"CONFIDENCE: 0.57 < {CONFIG.risk.min_confidence} minimum"]


def test_exactly_one_confidence_line_in_scope():
    for conf in (0.3, 0.57, 0.9):
        chk = _engine().evaluate(_idea(confidence=conf))
        passed, failed = _lines(chk, "CONFIDENCE")
        assert len(passed) + len(failed) == 1


# ── TAKER_3BAR: hard by default, soft when asked ────────────────────────


def test_taker_misalignment_refuses_by_default():
    assert CONFIG.scan.gate_mode_taker_3bar == "hard"
    eng = _engine()
    _taker(eng, [0.8, 0.7, 0.9])
    passed, failed = _lines(eng.evaluate(_idea(confidence=0.9)), "TAKER_3BAR")
    assert passed == [] and len(failed) == 1 and "not aligned" in failed[0]


def test_soft_taker_takes_its_penalty_off_the_scan_score(scan_cfg):
    scan_cfg(gate_mode_taker_3bar="soft", gate_penalty_taker_3bar=0.10)
    eng = _engine()
    _taker(eng, [0.8, 0.7, 0.9])
    chk = eng.evaluate(_idea(confidence=0.65))
    passed, failed = _lines(chk, "TAKER_3BAR")
    assert failed == [] and "soft fail, scan score -0.10" in passed[0]
    c_passed, c_failed = _lines(chk, "CONFIDENCE")
    assert c_failed == [] and c_passed[0].startswith("CONFIDENCE: 0.55 OK")
    assert "TAKER_3BAR -0.10" in c_passed[0]


def test_a_soft_penalty_can_take_the_idea_under_its_floor(scan_cfg):
    scan_cfg(gate_mode_taker_3bar="soft", gate_penalty_taker_3bar=0.10)
    eng = _engine()
    _taker(eng, [0.8, 0.7, 0.9])
    chk = eng.evaluate(_idea(confidence=0.57))
    _, c_failed = _lines(chk, "CONFIDENCE")
    assert len(c_failed) == 1 and c_failed[0].startswith("CONFIDENCE: 0.47 <")


def test_soft_taker_never_softens_a_live_evaluation(scan_cfg):
    scan_cfg(gate_mode_taker_3bar="soft")
    eng = _engine()
    _taker(eng, [0.8, 0.7, 0.9])
    chk = eng.evaluate(_idea(confidence=0.9), live_mode=True, live_equity=10_000.0,
                       live_book=(), live_open_count=0)
    passed, failed = _lines(chk, "TAKER_3BAR")
    assert passed == [] and len(failed) == 1


def test_soft_taker_never_softens_an_engine_idea(scan_cfg):
    scan_cfg(gate_mode_taker_3bar="soft")
    eng = _engine()
    _taker(eng, [0.8, 0.7, 0.9])
    passed, failed = _lines(eng.evaluate(_idea(source="analyzer", confidence=0.9)), "TAKER_3BAR")
    assert passed == [] and len(failed) == 1


def test_a_confirming_taker_run_passes_in_scope():
    eng = _engine()
    _taker(eng, [1.2, 1.3, 1.1])
    passed, failed = _lines(eng.evaluate(_idea(confidence=0.9)), "TAKER_3BAR")
    assert failed == [] and "confirmed" in passed[0]


# ── BID_DOMINANCE: the scanner's own ratio ──────────────────────────────


def test_bid_dominance_refuses_under_the_ratio_by_default():
    eng = _engine()
    eng.set_order_flow_signal(_sig(bid_top=110_000, ask_top=100_000))   # 1.10
    passed, failed = _lines(eng.evaluate(_idea(confidence=0.9)), "BID_DOMINANCE")
    assert passed == [] and "1.10:1 is under 1.20:1" in failed[0]


def test_a_lower_scan_ratio_admits_the_same_book_on_paper_only(scan_cfg):
    scan_cfg(gate_bid_dominance_ratio=1.1)
    eng = _engine()
    eng.set_order_flow_signal(_sig(bid_top=110_000, ask_top=100_000))
    passed, failed = _lines(eng.evaluate(_idea(confidence=0.9)), "BID_DOMINANCE")
    assert failed == [] and "1.10:1 meets 1.10:1" in passed[0]
    # The same book on a live evaluation is held to the house ratio.
    live = eng.evaluate(_idea(confidence=0.9), live_mode=True, live_equity=10_000.0,
                        live_book=(), live_open_count=0)
    l_passed, l_failed = _lines(live, "BID_DOMINANCE")
    assert l_passed == [] and len(l_failed) == 1


def test_soft_bid_dominance_penalises_instead_of_refusing(scan_cfg):
    scan_cfg(gate_mode_bid_dominance="soft", gate_penalty_bid_dominance=0.05)
    eng = _engine()
    eng.set_order_flow_signal(_sig(bid_top=100_000, ask_top=100_000))
    chk = eng.evaluate(_idea(confidence=0.70))
    passed, failed = _lines(chk, "BID_DOMINANCE")
    assert failed == [] and "soft fail, scan score -0.05" in passed[0]
    assert _lines(chk, "CONFIDENCE")[0][0].startswith("CONFIDENCE: 0.65 OK")


def test_an_unread_book_stays_a_refusal_however_the_mode_is_set(scan_cfg):
    """Unreadable is never a pass: the house fails closed on a book it could
    not read, and a lower ratio does not turn that into a measured pass."""
    scan_cfg(gate_bid_dominance_ratio=1.0)
    eng = _engine()
    eng.set_order_flow_signal(_sig(book_ok=False))
    passed, failed = _lines(eng.evaluate(_idea(confidence=0.9)), "BID_DOMINANCE")
    assert passed == [] and "unavailable" in failed[0]


# ── MTF_ALIGNMENT: the scan's own 4h trend ──────────────────────────────


def test_a_counter_trend_scan_idea_is_refused_on_paper():
    chk = _engine().evaluate(_idea(confidence=0.9, trend="bearish"))
    passed, failed = _lines(chk, "MTF_ALIGNMENT")
    assert passed == [] and "BEARISH opposes LONG" in failed[0]
    short = _engine().evaluate(_idea(confidence=0.9, direction=Direction.SHORT, trend="bullish"))
    assert "BULLISH opposes SHORT" in _lines(short, "MTF_ALIGNMENT")[1][0]


def test_an_aligned_scan_idea_passes_and_an_unread_trend_is_a_skip():
    aligned = _engine().evaluate(_idea(confidence=0.9, trend="bullish"))
    assert "aligned (scan bars)" in _lines(aligned, "MTF_ALIGNMENT")[0][0]
    unread = _engine().evaluate(_idea(confidence=0.9, trend=""))
    assert _lines(unread, "MTF_ALIGNMENT") == (
        ["MTF_ALIGNMENT: aligned or skipped (no data)"], [])


def test_the_scan_trend_tag_means_nothing_to_a_live_evaluation():
    chk = _engine().evaluate(_idea(confidence=0.9, trend="bearish"), live_mode=True,
                             live_equity=10_000.0, live_book=(), live_open_count=0)
    assert _lines(chk, "MTF_ALIGNMENT") == (
        ["MTF_ALIGNMENT: aligned or skipped (no data)"], [])


def test_soft_mtf_penalises_and_a_boost_adds(scan_cfg):
    scan_cfg(gate_mode_mtf_alignment="soft", gate_penalty_mtf_alignment=0.10,
             gate_boost_mtf_alignment=0.05)
    opposed = _engine().evaluate(_idea(confidence=0.70, trend="bearish"))
    assert "soft fail, scan score -0.10" in _lines(opposed, "MTF_ALIGNMENT")[0][0]
    assert _lines(opposed, "CONFIDENCE")[0][0].startswith("CONFIDENCE: 0.60 OK")
    aligned = _engine().evaluate(_idea(confidence=0.70, trend="bullish"))
    assert "(scan score +0.05)" in _lines(aligned, "MTF_ALIGNMENT")[0][0]
    assert _lines(aligned, "CONFIDENCE")[0][0].startswith("CONFIDENCE: 0.75 OK")


def test_a_switched_off_mtf_gate_stays_off_in_scope():
    old = CONFIG.risk.mtf_alignment_gate_enabled
    object.__setattr__(CONFIG.risk, "mtf_alignment_gate_enabled", False)
    try:
        chk = _engine().evaluate(_idea(confidence=0.9, trend="bearish"))
        assert _lines(chk, "MTF_ALIGNMENT") == (
            ["MTF_ALIGNMENT: aligned or skipped (no data)"], [])
    finally:
        object.__setattr__(CONFIG.risk, "mtf_alignment_gate_enabled", old)


# ── LIQUIDITY: read at the tap, on paper scan ideas only ────────────────


def test_a_wide_spread_refuses_a_paper_scan_idea():
    eng = _engine()
    eng.set_order_flow_signal(_sig(spread_bps=10_000.0))
    passed, failed = _lines(eng.evaluate(_idea(confidence=0.9)), "LIQUIDITY")
    assert passed == [] and len(failed) == 1 and "spread" in failed[0]


def test_a_read_book_passes_and_may_boost(scan_cfg):
    eng = _engine()
    eng.set_order_flow_signal(_sig(bid_top=5_000_000, ask_top=1_000_000))
    chk = eng.evaluate(_idea(confidence=0.9))
    assert _lines(chk, "LIQUIDITY") == (["LIQUIDITY: spread and top depth OK"], [])
    scan_cfg(gate_boost_liquidity=0.05)
    boosted = eng.evaluate(_idea(confidence=0.60))
    assert "(scan score +0.05)" in _lines(boosted, "LIQUIDITY")[0][0]
    assert _lines(boosted, "CONFIDENCE")[0][0].startswith("CONFIDENCE: 0.65 OK")


def test_no_reading_is_a_skip_not_a_pass_and_never_a_boost(scan_cfg):
    scan_cfg(gate_boost_liquidity=0.05)
    for eng, why in ((_engine(), "no fresh order flow data"),
                     (_engine(order_flow=False), "no fresh order flow data")):
        chk = eng.evaluate(_idea(confidence=0.60))
        assert _lines(chk, "LIQUIDITY") == ([f"LIQUIDITY: skipped ({why})"], [])
        assert "LIQUIDITY" not in _lines(chk, "CONFIDENCE")[0][0]
    # A stale reading is no reading.
    eng = _engine()
    eng.set_order_flow_signal(_sig(age_s=900))
    assert "skipped" in _lines(eng.evaluate(_idea(confidence=0.9)), "LIQUIDITY")[0][0]
    # A book the reading never resolved is not a measured pass.
    eng = _engine()
    eng.set_order_flow_signal(_sig(book_ok=False))
    chk = eng.evaluate(_idea(confidence=0.9))
    assert _lines(chk, "LIQUIDITY") == (["LIQUIDITY: skipped (order book not read)"], [])


def test_liquidity_is_not_a_line_outside_the_scope():
    eng = _engine()
    eng.set_order_flow_signal(_sig(spread_bps=10_000.0))
    for chk in (eng.evaluate(_idea(source="analyzer", confidence=0.9)),
                eng.evaluate(_idea(confidence=0.9), live_mode=True, live_equity=10_000.0,
                             live_book=(), live_open_count=0)):
        assert _lines(chk, "LIQUIDITY") == ([], [])


# ── the scope leaves every other line alone ─────────────────────────────


_SCOPED = ("CONFIDENCE", "MTF_ALIGNMENT", "TAKER_3BAR", "BID_DOMINANCE", "LIQUIDITY")


def _others(chk):
    def keep(line):
        return not line.startswith(tuple(g + ":" for g in _SCOPED))
    return (sorted(filter(keep, chk.checks_passed)), sorted(filter(keep, chk.checks_failed)))


def test_every_unscoped_line_is_the_one_the_house_gate_writes(scan_cfg):
    """The scope touches five gate names. Every other check reads the same
    for one scan-card idea with the scope on as with it off, and the size
    the gate decides is the same figure."""
    idea = _idea(confidence=0.9)
    in_scope = _engine().evaluate(idea)
    scan_cfg(gate_reweight_enabled=False)
    house = _engine().evaluate(idea)
    assert _others(in_scope) == _others(house)
    assert _others(in_scope)[0], "fixture must produce unscoped lines to compare"
    assert in_scope.position_size_usd == house.position_size_usd
    # And with the scope off the five names read the house's own wording.
    assert _lines(house, "CONFIDENCE") == (["CONFIDENCE: 0.9 OK"], [])
    assert _lines(house, "LIQUIDITY") == ([], [])


# ── the weights themselves ──────────────────────────────────────────────


def test_the_tally_clamps_and_keeps_an_unread_score_unread():
    t = scope.ScanGateTally()
    assert t.adjusted(None) is None
    t.penalties["X"] = 0.9
    assert t.adjusted(0.5) == 0.0
    t2 = scope.ScanGateTally(boosts={"Y": 0.9})
    assert t2.adjusted(0.5) == 1.0
    assert scope.ScanGateTally().tally_words() == "no gate weights"


def test_an_unknown_mode_word_is_hard(scan_cfg):
    cfg = scan_cfg(gate_mode_taker_3bar="lenient")
    assert scope.gate_mode(scope.TAKER_3BAR, cfg) == "hard"
    assert scope.gate_mode("NOT_A_GATE", cfg) == "hard"
    assert scope.gate_mode(scope.LIQUIDITY, cfg) == "hard"


def test_the_weights_are_env_configurable():
    """Read in a fresh interpreter: the defaults are import-time reads, and
    reloading `bot.config` in-process is forbidden
    (tests/test_no_test_reloads_the_config.py)."""
    from tests._env_subprocess import run_py

    out = run_py(
        "from bot.config import CONFIG as C; s = C.scan; "
        "print(s.gate_mode_taker_3bar, s.gate_mode_bid_dominance, "
        "s.gate_mode_mtf_alignment, s.gate_penalty_taker_3bar, "
        "s.gate_boost_liquidity, s.gate_bid_dominance_ratio, s.gate_reweight_enabled)",
        {"SCAN_GATE_MODE_TAKER_3BAR": "soft", "SCAN_GATE_MODE_BID_DOMINANCE": "SOFT",
         "SCAN_GATE_MODE_MTF_ALIGNMENT": "lenient",          # unknown word: hard
         "SCAN_GATE_PENALTY_TAKER_3BAR": "0.2", "SCAN_GATE_BOOST_LIQUIDITY": "0.07",
         "SCAN_GATE_BID_DOMINANCE_RATIO": "1.1", "SCAN_GATE_REWEIGHT_ENABLED": "false"})
    assert out.splitlines()[-1] == "soft soft hard 0.2 0.07 1.1 False"


def test_the_shipped_defaults():
    s = CONFIG.scan
    assert s.gate_reweight_enabled is True
    assert (s.gate_mode_taker_3bar, s.gate_mode_bid_dominance,
            s.gate_mode_mtf_alignment) == ("hard", "hard", "hard")
    assert (s.gate_boost_liquidity, s.gate_boost_mtf_alignment) == (0.0, 0.0)
    assert s.gate_bid_dominance_ratio == 1.2

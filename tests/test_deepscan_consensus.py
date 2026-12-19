"""Deep Scan ranks by how far its patterns agree, not by how many there are.

`bot/core/deepscan_score.py`. The count it replaces could not tell three
bullish patterns from two bullish and one bearish, and gave two symbols
pointing opposite ways one percentage (15 of 17 each: the two 88.24% rows).
"""
from __future__ import annotations

import dataclasses

import pytest

from bot.config import CONFIG
from bot.core import deepscan_score as ds
from bot.core.scan_levels import scan_levels


def _cp(signal, conf=0.8, name="P"):
    return {"name": name, "signal": signal, "confidence": conf}


def _hit(sym="A/USDT", chart=(), candles=None, **kw):
    h = {"symbol": sym, "price": 100.0, "chg": 1.0, "rsi": 55.0, "vol_spike": False,
         "vol_ratio": 1.5, "chart_patterns": list(chart), "candle_patterns": dict(candles or {}),
         "tf": "4h"}
    h.update(kw)
    return ds.score_hit(h)


@pytest.fixture
def scan_cfg():
    old = CONFIG.scan

    def _set(**kw):
        new_scan = dataclasses.replace(CONFIG.scan, **kw)
        object.__setattr__(CONFIG, "scan", new_scan)
        return new_scan

    yield _set
    object.__setattr__(CONFIG, "scan", old)


# ── weights and consensus ───────────────────────────────────────────────


def test_a_chart_pattern_weighs_twice_its_detector_score_on_its_side():
    assert ds.pattern_weights([_cp("bullish", 0.8)], {}) == (1.6, 0.0)
    assert ds.pattern_weights([_cp("bearish", 0.5)], {"hammer": "bullish"}) == (0.5, 1.0)
    assert ds.pattern_weights([_cp("neutral", 0.9)], {"doji": "neutral"}) == (0.0, 0.0)
    assert ds.pattern_weights(None, None) == (0.0, 0.0)


@pytest.mark.parametrize("conf", [None, "high", True, float("nan")])
def test_an_unscored_pattern_is_weighed_even_not_dropped_and_not_trusted(conf):
    bull, bear = ds.pattern_weights([_cp("bullish", conf)], {})
    assert (bull, bear) == (ds.CHART_WEIGHT * ds.UNSCORED, 0.0)


def test_consensus_is_the_signed_share_and_none_without_a_side():
    assert ds.consensus_of(3.0, 1.0) == 0.5
    assert ds.consensus_of(1.0, 3.0) == -0.5
    assert ds.consensus_of(2.0, 2.0) == 0.0
    assert ds.consensus_of(0.0, 0.0) is None


@pytest.mark.parametrize("c,want", [(1.0, "LONG"), (0.21, "LONG"), (0.2, None), (0.0, None),
                                    (-0.2, None), (-0.21, "SHORT"), (None, None)])
def test_mixed_is_not_a_direction(c, want):
    assert ds.direction_of(c) == want


# ── the rank ────────────────────────────────────────────────────────────


def test_conflicting_patterns_score_lower_than_agreeing_ones_of_the_same_count():
    agree = _hit("A/USDT", [_cp("bullish"), _cp("bullish"), _cp("bullish")])
    split = _hit("B/USDT", [_cp("bullish"), _cp("bullish"), _cp("bearish")])
    assert agree["raw_score"] == split["raw_score"] == 6
    assert agree["consensus"] == 1.0 and split["consensus"] == pytest.approx(1 / 3, abs=1e-4)
    assert agree["final_score"] > split["final_score"] > 0
    assert agree["direction"] == split["direction"] == "LONG"
    even = _hit("C/USDT", [_cp("bullish"), _cp("bearish")])
    assert even["consensus"] == 0.0 and even["direction"] is None and even["final_score"] == 0.0


def test_the_mixed_penalty_is_the_configured_one(scan_cfg):
    chart = [_cp("bullish"), _cp("bullish"), _cp("bearish")]
    base = _hit(chart=chart)["final_score"]          # 4.8 * 1/3 - 0.25 * 1.6
    assert base == pytest.approx(4.8 / 3 - 0.25 * 1.6)
    scan_cfg(deepscan_mixed_penalty=0.0)
    assert _hit(chart=chart)["final_score"] == pytest.approx(4.8 / 3)
    scan_cfg(deepscan_mixed_penalty=5.0)
    assert _hit(chart=chart)["final_score"] == 0.0   # floored, never negative


def test_two_hits_of_one_count_pointing_opposite_ways_do_not_tie():
    """The 0.8824 pair: one count, opposite directions, one percentage."""
    top = _hit("TOP/USDT", [_cp("bullish", 0.9)] * 4 + [_cp("bullish", 0.85)] * 4,
               {"hammer": "bullish"})                                   # count 17
    up = _hit("UP/USDT", [_cp("bullish", 0.90), _cp("bullish", 0.80), _cp("bullish", 0.74),
                          _cp("bullish", 0.70), _cp("bullish", 0.66), _cp("bullish", 0.63)],
              {"hammer": "bullish", "engulfing": "bullish", "piercing": "bullish"})
    down = _hit("DOWN/USDT", [_cp("bearish", 0.94), _cp("bearish", 0.86), _cp("bearish", 0.79),
                              _cp("bearish", 0.71), _cp("bearish", 0.69), _cp("bullish", 0.64)],
                {"shooting_star": "bearish", "dark_cloud": "bearish", "doji": "neutral"})
    assert up["raw_score"] == down["raw_score"] == 15 and top["raw_score"] == 17
    hits = ds.rank([down, up, top])
    ds.normalize(hits)
    assert up["direction"] == "LONG" and down["direction"] == "SHORT"
    assert up["score_norm"] != down["score_norm"]
    assert round(15 / 17, 4) == 0.8824
    assert round(up["score_norm"], 4) != 0.8824 or round(down["score_norm"], 4) != 0.8824
    # The one with a bullish pattern among its bearish ones agrees less.
    assert abs(down["consensus"]) < 1.0 == abs(up["consensus"])


def test_an_exact_tie_breaks_on_agreement_then_count_then_symbol():
    a = {"symbol": "B/USDT", "final_score": 2.0, "consensus": 0.5, "raw_score": 4, "tf": "4h"}
    b = {"symbol": "A/USDT", "final_score": 2.0, "consensus": -0.9, "raw_score": 3, "tf": "4h"}
    c = {"symbol": "C/USDT", "final_score": 2.0, "consensus": 0.9, "raw_score": 5, "tf": "4h"}
    d = {"symbol": "D/USDT", "final_score": 2.0, "consensus": 0.9, "raw_score": 5, "tf": "4h"}
    e = {"symbol": "E/USDT", "final_score": 3.0, "consensus": None, "raw_score": 0, "tf": "4h"}
    for order in ([a, b, c, d, e], [e, d, c, b, a], [c, a, e, b, d]):
        assert [h["symbol"][0] for h in ds.rank(order)] == ["E", "C", "D", "A", "B"]


def test_a_full_tie_breaks_on_the_universes_own_order_when_the_sweep_gives_one():
    # The sweep reads its universe majors first. With every score tied the
    # list must stay in that order, not fall to the alphabet (which puts
    # 1000BONK ahead of BTC), and not depend on which fetch answered first.
    universe = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "ADA/USDT"]
    tied = [{"symbol": s, "final_score": 2.0, "consensus": 0.5, "raw_score": 4, "tf": "4h"}
            for s in ("ADA/USDT", "SOL/USDT", "ZZZ/USDT", "BTC/USDT", "AAA/USDT", "ETH/USDT")]
    want = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "ADA/USDT", "AAA/USDT", "ZZZ/USDT"]
    for order in (tied, tied[::-1], tied[3:] + tied[:3]):
        assert [h["symbol"] for h in ds.rank(order, universe=universe)] == want
    # A symbol the universe does not name comes after the ones it does, by name.
    # And the universe only breaks ties: a better score still leads.
    best = {"symbol": "ZZZ/USDT", "final_score": 3.0, "consensus": 0.5, "raw_score": 4, "tf": "4h"}
    assert ds.rank(tied[:2] + [best], universe=universe)[0] is best
    # With no universe given the tie falls to the symbol, as before.
    assert [h["symbol"] for h in ds.rank(tied)][:2] == ["AAA/USDT", "ADA/USDT"]
    # A universe that lists a symbol twice places it at its first mention.
    twice = ds.rank(tied, universe=["SOL/USDT", "BTC/USDT", "SOL/USDT"])
    assert [h["symbol"] for h in twice][:2] == ["SOL/USDT", "BTC/USDT"]


def test_the_count_is_kept_beside_the_rank():
    h = _hit(chart=[_cp("bullish")], candles={"hammer": "bullish"}, rsi=75.0, vol_spike=True)
    assert h["raw_score"] == 2 + 1 + 2 + 1 == ds.raw_count(
        h["chart_patterns"], h["candle_patterns"], 75.0, True)
    assert ds.raw_count([], {}, None, False) == 0


def test_normalize_reads_the_final_score_and_falls_back_to_the_count():
    hits = ds.rank([_hit("A/USDT", [_cp("bullish"), _cp("bullish")]),
                    _hit("B/USDT", [_cp("bullish")])])
    ds.normalize(hits)
    assert [h["score_norm"] for h in hits] == [1.0, 0.5]
    counted = [{"symbol": "A", "score": 16}, {"symbol": "B", "score": 12}]
    ds.normalize(counted)
    assert counted[1]["score_norm"] == 12 / 16
    zero = [{"symbol": "A", "final_score": 0.0}]
    ds.normalize(zero)
    assert zero[0]["score_norm"] == 0.0
    ds.normalize([])


def test_a_hit_nobody_scored_ranks_last_and_gets_no_figure():
    # A measured zero is a score; no score at all is not one. The unscored
    # hit used to read as 0.0 on both counts and tie with the measured zero.
    scored = {"symbol": "A/USDT", "final_score": 2.0, "consensus": 0.5, "raw_score": 4, "tf": "4h"}
    zero = {"symbol": "Z/USDT", "final_score": 0.0, "consensus": 0.0, "raw_score": 2, "tf": "4h"}
    for junk in (None, "2.0", float("nan"), True):
        unscored = {"symbol": "B/USDT", "final_score": junk, "consensus": 0.9, "raw_score": 9,
                    "tf": "4h"}
        for order in ([unscored, zero, scored], [zero, scored, unscored]):
            assert [h["symbol"][0] for h in ds.rank(order)] == ["A", "Z", "B"], junk
        hits = [dict(scored), dict(zero), dict(unscored)]
        ds.normalize(hits)
        assert [h["score_norm"] for h in hits] == [1.0, 0.0, None], junk
    # A count nobody wrote does not outrank a count of zero either.
    counted = {"symbol": "C/USDT", "final_score": 2.0, "consensus": 0.5, "raw_score": 0, "tf": "4h"}
    uncounted = {"symbol": "A/USDT", "final_score": 2.0, "consensus": 0.5, "raw_score": None,
                 "tf": "4h"}
    assert [h["symbol"][0] for h in ds.rank([uncounted, counted])] == ["C", "A"]


def test_every_hit_unscored_is_no_figure_for_any_of_them():
    hits = [{"symbol": "A"}, {"symbol": "B", "score": None}]
    ds.normalize(hits)
    assert [h["score_norm"] for h in hits] == [None, None]


# ── levels, and when there are none ─────────────────────────────────────


def _levelled(**kw):
    h = _hit(chart=[_cp("bullish"), _cp("bullish")], **kw)
    return ds.stamp_levels(h, atr=2.0)


def test_a_directional_hit_gets_the_fullscan_helpers_levels():
    h = _levelled()
    want = scan_levels("LONG", 100.0, 2.0)
    assert "no_levels" not in h
    assert (h["entry"], h["stop_loss"], h["tp1"], h["tp2"]) == (
        want.entry, want.stop, want.tp1, want.tp2)
    assert h["entry"] == pytest.approx(100.0 - CONFIG.scan.entry_offset_atr * 2.0)
    assert h["entry_offset_atr"] == 0.15 and h["rr"] == round(want.rr, 2)
    assert h["sl_basis"] == want.sl_basis and h["tp_basis"] == want.tp_basis
    short = ds.stamp_levels(_hit(chart=[_cp("bearish"), _cp("bearish")]), atr=2.0)
    assert short["entry"] > 100.0 > short["tp1"] and short["stop_loss"] > short["entry"]


@pytest.mark.parametrize("kw,atr,why", [
    ({"chart": [_cp("bullish"), _cp("bearish")]}, 2.0, ds.NO_DIRECTION),
    ({"chart": [], "candles": {}}, 2.0, ds.NO_DIRECTION),
    ({"chart": [_cp("bullish")], "rsi": 70.5}, 2.0, ds.NO_RSI),
    ({"chart": [_cp("bearish")], "rsi": 29.0}, 2.0, ds.NO_RSI),
    ({"chart": [_cp("bullish")], "vol_ratio": 1.19}, 2.0, ds.NO_VOLUME),
    ({"chart": [_cp("bullish")], "vol_ratio": None}, 2.0, ds.NO_VOLUME),
    ({"chart": [_cp("bullish")]}, None, ds.NO_ATR),
    ({"chart": [_cp("bullish")]}, 0.0, ds.NO_ATR),
    ({"chart": [_cp("bullish")]}, float("nan"), ds.NO_ATR),
])
def test_a_hit_that_fails_a_filter_carries_the_reason_and_no_levels(kw, atr, why):
    h = ds.stamp_levels(_hit(**kw), atr=atr)
    assert h["no_levels"] == why
    assert [k for k in ds.LEVEL_KEYS if k in h] == []


@pytest.mark.parametrize("kw", [
    {"rsi": 70.0}, {"rsi": None},                       # at the limit; unread is not past it
    {"vol_ratio": 1.2}, {"vol_ratio": 0.4, "vol_spike": True},
])
def test_the_filters_admit_the_boundary_and_an_unread_rsi(kw):
    h = ds.stamp_levels(_hit(chart=[_cp("bullish")], **kw), atr=2.0)
    assert "no_levels" not in h and h["entry"] < 100.0


def test_an_overbought_short_and_an_oversold_long_are_not_refused():
    assert "no_levels" not in ds.stamp_levels(_hit(chart=[_cp("bearish")], rsi=85.0), atr=2.0)
    assert "no_levels" not in ds.stamp_levels(_hit(chart=[_cp("bullish")], rsi=20.0), atr=2.0)


# ── the 90m pass and the merge ──────────────────────────────────────────


def test_the_two_pass_mode_is_asked_for(scan_cfg):
    assert CONFIG.scan.deepscan_90m_enabled is False
    assert ds.deepscan_timeframes("4h") is None
    assert ds.deepscan_timeframes("90m") == ["90m"]
    assert ds.deepscan_timeframes("90m+4h") == ["90m", "4h"]
    assert ds.deepscan_timeframes("1h") is None and ds.deepscan_timeframes("all") is None
    cfg = scan_cfg(deepscan_90m_enabled=True)
    assert ds.deepscan_timeframes("4h", cfg) == ["90m", "4h"]
    assert ds.deepscan_timeframes("1h", cfg) is None


def test_a_pass_nobody_scored_is_not_weighed_against_the_other():
    slow = ds.stamp_levels(_hit("A/USDT", [_cp("bullish"), _cp("bullish")], tf="4h"), atr=2.0)
    fast = ds.stamp_levels(_hit("A/USDT", [_cp("bullish", 0.6)], tf="90m", price=101.0), atr=0.8)
    # The 90m pass lost its score: the 4h hit stands as it was, unmerged. It
    # used to be merged as "agreeing, with a score of zero".
    (kept,) = ds.merge_timeframes([dict(fast, final_score=None), dict(slow)])
    assert kept == slow and kept["tf"] == "4h" and "tf_scores" not in kept
    # The 4h pass lost its score: the scored 90m hit is the one that stands.
    (kept,) = ds.merge_timeframes([dict(fast), dict(slow, final_score=None)])
    assert kept == fast and kept["tf"] == "90m"
    # Both arms still merge when both are scored.
    (both,) = ds.merge_timeframes([dict(fast), dict(slow)])
    assert both["tf"] == "90m+4h"
    assert both["raw_score"] == slow["raw_score"] + fast["raw_score"]
    # A count one pass did not write is not summed as zero.
    (odd,) = ds.merge_timeframes([dict(fast, raw_score=None), dict(slow)])
    assert odd["tf"] == "90m+4h" and odd["raw_score"] is None


def test_a_symbol_on_both_timeframes_the_same_way_becomes_one_stronger_hit():
    slow = ds.stamp_levels(_hit("A/USDT", [_cp("bullish"), _cp("bullish")], tf="4h"), atr=2.0)
    fast = ds.stamp_levels(_hit("A/USDT", [_cp("bullish", 0.6)], tf="90m", price=101.0), atr=0.8)
    only = _hit("B/USDT", [_cp("bearish")], tf="90m")
    merged = ds.merge_timeframes([fast, only, slow])
    assert [(h["symbol"], h["tf"]) for h in merged] == [("A/USDT", "90m+4h"), ("B/USDT", "90m")]
    a = merged[0]
    assert a["final_score"] == pytest.approx(slow["final_score"] + fast["final_score"])
    assert a["tf_scores"] == {"90m": fast["final_score"], "4h": slow["final_score"]}
    assert a["raw_score"] == slow["raw_score"] + fast["raw_score"]
    assert a["direction"] == "LONG" and "tf_conflict" not in a
    # The levels and the price are the 4h hit's: one helper, one basis.
    assert a["entry"] == slow["entry"] and a["price"] == 100.0
    assert merged[1] is only
    # The inputs are not rewritten.
    assert slow["tf"] == "4h" and "tf_scores" not in slow


def test_timeframes_that_disagree_keep_the_4h_hit_marked_and_marked_down():
    slow = ds.stamp_levels(_hit("A/USDT", [_cp("bullish"), _cp("bullish")], tf="4h"), atr=2.0)
    fast = _hit("A/USDT", [_cp("bearish")], tf="90m")
    (a,) = ds.merge_timeframes([slow, fast])
    assert a["tf"] == "4h" and a["tf_conflict"] is True and a["direction"] == "LONG"
    assert a["final_score"] == pytest.approx(
        slow["final_score"] - CONFIG.scan.deepscan_mixed_penalty * fast["final_score"])
    assert a["final_score"] < slow["final_score"]
    assert a["entry"] == slow["entry"]
    # A mixed 90m beside a directional 4h is a disagreement too.
    mixed = _hit("A/USDT", [_cp("bullish"), _cp("bearish")], tf="90m")
    (b,) = ds.merge_timeframes([slow, mixed])
    assert b["tf_conflict"] is True and b["tf"] == "4h"


def test_agreement_across_timeframes_outranks_the_same_hit_alone():
    slow = _hit("A/USDT", [_cp("bullish"), _cp("bullish")], tf="4h")
    fast = _hit("A/USDT", [_cp("bullish")], tf="90m")
    alone = _hit("B/USDT", [_cp("bullish"), _cp("bullish")], tf="4h")
    ranked = ds.rank(ds.merge_timeframes([alone, slow, fast]))
    assert [h["symbol"] for h in ranked] == ["A/USDT", "B/USDT"]

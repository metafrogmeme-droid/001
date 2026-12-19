"""The Deep Scan sweep, driven end to end on bars it can read a side from.

`DeepScanSkill._sweep` with a stand-in exchange. Each hit must carry what
the sweep MEASURED (a direction from its patterns' weights, a volume ratio
off the bars, levels from the /fullscan helper or the reason there are
none), the 90m pass must be built from 15m candles and merged a symbol at a
time, and the order must be the same whichever fetch finished first.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bot.core import deepscan_score as ds
from bot.skills import skill_registry as reg
from bot.skills.scan_skill import _build_scan_payload, _deepscan_block

H4 = 4 * 3600 * 1000
M15 = 15 * 60 * 1000


def _series(n, step_ms, drift=0.004, base=100.0, last_vol=4000.0):
    """Two bars with the drift and one against it, a busy last bar."""
    out, p = [], base
    for i in range(n):
        o, c = p, p * (1 - drift if i % 3 == 2 else 1 + drift)
        out.append([i * step_ms, o, max(o, c) * 1.001, min(o, c) * 0.999, c,
                    last_vol if i == n - 1 else 1000.0])
        p = c
    return out


class _Ex:
    def __init__(self, calls, delay=None):
        self.calls, self.delay = calls, delay or {}

    async def fetch_ohlcv(self, sym, tf, limit=100):
        self.calls.append((sym, tf, limit))
        await asyncio.sleep(self.delay.get(sym, 0))
        if tf == "15m":
            return _series(limit, M15, base=50.0)
        return _series(100, H4)


def _engine(calls, delay=None):
    async def _ex():
        return _Ex(calls, delay)

    return SimpleNamespace(
        scanner=SimpleNamespace(_get_exchange=_ex, _get_futures_exchange=_ex),
        risk=SimpleNamespace(circuit_breaker_active=False), _last_deepscan_hits=None)


@pytest.fixture
def sweep(monkeypatch):
    """Run one sweep over a three-symbol universe with patterns stubbed to a
    known reading per symbol, and return (hits, calls, text)."""
    import bot.core.analyzer as analyzer
    import bot.core.chart_patterns as chart_patterns
    import bot.utils.website_sync as ws

    monkeypatch.setattr(reg, "DEEPSCAN_UNIVERSE", ["AAA/USDT", "BBB/USDT", "CCC/USDT"])
    monkeypatch.setattr(reg, "TRADFI_PERPETUALS", [])
    monkeypatch.setattr(ws, "sync_scan_in_background", lambda p: pushed.append(p))
    pushed: list = []
    readings = {
        100.0: {"AAA/USDT": [("bullish", 0.9), ("bullish", 0.8)],
                "BBB/USDT": [("bearish", 0.9), ("bearish", 0.8)],
                "CCC/USDT": [("bullish", 0.9), ("bearish", 0.9)]},
        50.0: {"AAA/USDT": [("bullish", 0.7)], "BBB/USDT": [("bullish", 0.7)], "CCC/USDT": []},
    }
    order: list = []

    def fake_chart(opens, highs, lows, closes, volumes=None):
        base = 100.0 if float(opens[0]) > 75 else 50.0
        sym = order.pop(0)
        return [{"name": f"P{i}", "signal": s, "confidence": c}
                for i, (s, c) in enumerate(readings[base][sym])]

    monkeypatch.setattr(chart_patterns, "scan_all_chart_patterns", fake_chart)
    monkeypatch.setattr(analyzer, "_detect_candlestick_patterns", lambda *a: {})

    def run(timeframe="4h", delay=None):
        calls: list = []
        passes = ds.deepscan_timeframes(timeframe) or [timeframe]
        order[:] = ["AAA/USDT", "BBB/USDT", "CCC/USDT"] * len(passes)
        engine = _engine(calls, delay)
        text = asyncio.run(reg.DeepScanSkill()._sweep(engine, timeframe=timeframe))
        return engine._last_deepscan_hits, calls, text, pushed

    return run


def test_each_hit_carries_the_direction_its_patterns_point(sweep):
    hits, calls, _text, _ = sweep()
    by = {h["symbol"]: h for h in hits}
    assert by["AAA/USDT"]["direction"] == "LONG" and by["AAA/USDT"]["consensus"] == 1.0
    assert by["BBB/USDT"]["direction"] == "SHORT" and by["BBB/USDT"]["consensus"] == -1.0
    assert by["CCC/USDT"]["direction"] is None and by["CCC/USDT"]["consensus"] == 0.0
    # The mixed one ranks last although its pattern count is the same.
    assert [h["symbol"] for h in hits] == ["AAA/USDT", "BBB/USDT", "CCC/USDT"]
    assert by["CCC/USDT"]["raw_score"] == by["AAA/USDT"]["raw_score"]
    assert by["CCC/USDT"]["score_norm"] == 0.0 < by["AAA/USDT"]["score_norm"] == 1.0
    assert {tf for _s, tf, _l in calls} == {"4h"}


def test_the_volume_ratio_is_measured_and_no_hit_keeps_an_atr(sweep):
    hits, *_ = sweep()
    for h in hits:
        assert h["vol_ratio"] == pytest.approx(4000.0 / (19 * 1000.0 + 4000.0) * 20)
        assert "atr" not in h


def test_levels_come_from_the_fullscan_helper_or_a_reason_is_given(sweep):
    hits, *_ = sweep()
    by = {h["symbol"]: h for h in hits}
    long, short, mixed = by["AAA/USDT"], by["BBB/USDT"], by["CCC/USDT"]
    assert mixed["no_levels"] == "mixed" and "entry" not in mixed
    for h in (long, short):
        assert "no_levels" not in h and h["entry_offset_atr"] == 0.15
        risk = abs(h["entry"] - h["stop_loss"])
        assert 0 < risk <= 0.02 * h["entry"] * (1 + 1e-9)
        assert h["rr"] >= 1.5
    assert long["stop_loss"] < long["entry"] < long["price"] < long["tp1"]
    assert short["stop_loss"] > short["entry"] > short["price"] > short["tp1"]


def test_the_order_does_not_depend_on_which_fetch_finished_first(sweep):
    first, *_ = sweep()
    slow_first, *_ = sweep(delay={"AAA/USDT": 0.03, "BBB/USDT": 0.01})
    key = [(h["symbol"], h["tf"], h["final_score"]) for h in first]
    assert key == [(h["symbol"], h["tf"], h["final_score"]) for h in slow_first]


def test_the_90m_pass_reads_15m_candles_and_builds_closed_90m_bars(sweep):
    hits, calls, _text, _ = sweep("90m")
    assert {(tf, limit) for _s, tf, limit in calls} == {("15m", ds.SOURCE_LIMIT_90M)}
    assert hits and {h["tf"] for h in hits} == {"90m"}
    # CCC read no pattern on 90m. Its volume spike still lists it, with no
    # direction and no levels: a spike is not a side.
    assert {h["symbol"]: h["direction"] for h in hits} == {
        "AAA/USDT": "LONG", "BBB/USDT": "LONG", "CCC/USDT": None}
    ccc = next(h for h in hits if h["symbol"] == "CCC/USDT")
    assert ccc["consensus"] is None and ccc["no_levels"] == "mixed" and ccc["final_score"] == 0.0


def test_the_two_pass_mode_merges_a_symbol_into_one_hit(sweep):
    hits, calls, text, _ = sweep("90m+4h")
    assert {tf for _s, tf, _l in calls} == {"15m", "4h"}
    by = {h["symbol"]: h for h in hits}
    assert len(hits) == len(by) == 3, "one hit a symbol"
    assert by["AAA/USDT"]["tf"] == "90m+4h" and "tf_conflict" not in by["AAA/USDT"]
    assert by["BBB/USDT"]["tf"] == "4h" and by["BBB/USDT"]["tf_conflict"] is True
    assert by["BBB/USDT"]["direction"] == "SHORT"
    assert by["CCC/USDT"]["tf"] == "4h"
    assert hits[0]["symbol"] == "AAA/USDT", "agreement on both timeframes ranks first"
    # The levels are the 4h pass's, at the 4h price.
    assert by["AAA/USDT"]["price"] > 75
    assert "90M+4H" in text and "timeframes disagree" in text


def test_the_card_says_the_side_the_agreement_and_the_levels_or_why_not(sweep):
    _hits, _calls, text, _ = sweep()
    assert "<b>LONG</b>" in text and "<b>SHORT</b>" in text and "<b>MIXED</b>" in text
    assert "agreement <code>100%</code>" in text and "agreement <code>0%</code>" in text
    assert "Limit <code>" in text and "R:R <code>" in text
    assert "No levels: patterns disagree, no direction." in text


def test_the_push_still_sends_no_scan_blocks_and_the_block_carries_the_reading(sweep):
    hits, _calls, _text, pushed = sweep()
    (payload,) = pushed
    for key in ("entry_cards", "symbols", "entry_cards_read"):
        assert key not in payload
    rows = {r["symbol"]: r for r in payload["deepscan"]["hits"]}
    a, c = rows["AAA/USDT"], rows["CCC/USDT"]
    # Two chart patterns (2 each) and the volume spike (1): the old count.
    assert (a["direction"], a["consensus"], a["raw_score"]) == ("LONG", 1.0, 5)
    assert a["score"] == a["score_norm"] == 1.0 and a["tf"] == "4h"
    assert a["entry"] == hits[0]["entry"] and a["rr"] == hits[0]["rr"]
    assert a["sl_basis"] in ("swing", "cap_atr", "cap_pct")
    assert c["direction"] is None and c["no_levels"] == "mixed" and "entry" not in c


def test_a_hit_nobody_ranked_gets_no_direction_on_the_wire():
    old = {"symbol": "X/USDT", "price": 1.0, "score_norm": 0.5, "tf": "4h"}
    (row,) = _deepscan_block([old])
    assert "direction" not in row and "consensus" not in row and "no_levels" not in row
    assert reg.deepscan_hit_lines(old) == []


def test_levels_travel_whole_or_not_at_all():
    h = {"symbol": "X/USDT", "price": 1.0, "direction": "LONG", "consensus": 0.9,
         "raw_score": 4, "score_norm": 1.0, "vol_ratio": float("nan"), "tf": "4h",
         "entry": 0.99, "stop_loss": 0.97, "tp1": 1.03, "tp2": float("inf"), "rr": 2.0,
         "entry_offset_atr": 0.15, "sl_pct": 2.0, "sl_basis": "cap_pct", "tp_basis": "r_multiple"}
    (row,) = _deepscan_block([h])
    assert row["no_levels"] == "unread" and "entry" not in row and row["vol_ratio"] is None
    h["tp2"] = 1.05
    (row,) = _deepscan_block([h])
    assert row["entry"] == 0.99 and "no_levels" not in row
    import json
    json.dumps(_build_scan_payload([], None, deepscan_hits=[h], scanned=False), allow_nan=False)


def test_no_deepscan_field_is_a_position_size():
    import re
    h = {"symbol": "X/USDT", "price": 1.0, "direction": "LONG", "consensus": 0.9,
         "raw_score": 4, "score_norm": 1.0, "vol_ratio": 1.4, "tf": "4h", "tf_conflict": True,
         "entry": 0.99, "stop_loss": 0.97, "tp1": 1.03, "tp2": 1.05, "rr": 2.0,
         "entry_offset_atr": 0.15, "sl_pct": 2.0, "sl_basis": "cap_pct", "tp_basis": "r_multiple"}
    (row,) = _deepscan_block([h])
    sized = re.compile(r"(contracts|quantity|qty|size|notional|margin|usd)", re.I)
    assert [k for k in row if sized.search(k)] == []

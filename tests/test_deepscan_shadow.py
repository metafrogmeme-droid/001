"""Deep Scan hits are shadow-traded in a ledger of their own.

`bot/core/deepscan_shadow.py`. The gate ledger (`data/shadow_book.json`)
prices gates: a Deep Scan hit was refused by nothing and must not appear
there. Its rows carry ``source: "deepscan"`` and live in their own file.
"""
from __future__ import annotations

import json

import pytest

from bot.core import deepscan_score as ds
from bot.core import deepscan_shadow as dsh
from bot.core import shadow_book
from bot.core.shadow_book import ShadowBook

T0 = 1_793_491_200.0 + 600          # ten minutes into a 4h bar


def _hit(sym="SOL/USDT", side="bullish", tf="4h", **kw):
    h = {"symbol": sym, "price": 100.0, "chg": 1.0, "rsi": 55.0, "vol_spike": False,
         "vol_ratio": 1.5, "tf": tf, "candle_patterns": {},
         "chart_patterns": [{"name": "P", "signal": side, "confidence": 0.8}] * 2}
    h.update(kw)
    ds.score_hit(h)
    return ds.stamp_levels(h, atr=2.0)


@pytest.fixture
def book(tmp_path):
    return ShadowBook(state_file=str(tmp_path / "deepscan.json"))


def _rows(book):
    with open(book.state_file, encoding="utf-8") as f:
        return json.load(f)["trades"]


def test_a_hit_with_levels_becomes_a_pending_limit_marked_as_deep_scans(book):
    h = _hit()
    assert dsh.record_hits([h], book=book, now_ts=T0) == 1
    (row,) = _rows(book)
    assert row["source"] == "deepscan" and row["scope"] == "deepscan"
    assert row["gates"] == ["DEEPSCAN:4h"] and row["gate"] == "DEEPSCAN:4h"
    assert (row["symbol"], row["direction"], row["status"]) == ("SOL/USDT", "LONG", "pending")
    assert (row["entry"], row["sl"], row["tp"]) == (h["entry"], h["stop_loss"], h["tp1"])
    assert row["expiry_basis"] == "bar_tied" and row["expires_ts"] > T0 + 14400


def test_a_hit_with_no_levels_writes_nothing(book):
    mixed = ds.stamp_levels(ds.score_hit({
        "symbol": "X/USDT", "price": 1.0, "rsi": 50.0, "vol_ratio": 2.0, "tf": "4h",
        "chart_patterns": [{"signal": "bullish", "confidence": 0.8},
                           {"signal": "bearish", "confidence": 0.8}],
        "candle_patterns": {}}), atr=0.02)
    assert mixed["no_levels"] == "mixed"
    thin = _hit("Y/USDT", vol_ratio=0.5)
    assert thin["no_levels"] == "volume"
    assert dsh.record_hits([mixed, thin, {}, {"symbol": "Z/USDT", "direction": "LONG"}],
                           book=book, now_ts=T0) == 0
    assert book.counts() == ShadowBook(state_file=book.state_file + ".none").counts()


def test_a_hit_with_levels_and_no_price_writes_nothing(book):
    # The row records the price the levels were placed against. Levels with
    # no price beside them are a malformed hit, not a hit priced at zero.
    for junk in (None, 0, -1.0, "100", float("nan"), True):
        assert dsh.record_hits([dict(_hit(), price=junk)], book=book, now_ts=T0) == 0, junk
    gone = _hit()
    del gone["price"]
    assert dsh.record_hits([gone], book=book, now_ts=T0) == 0
    assert book.counts() == ShadowBook(state_file=book.state_file + ".none").counts()
    # And the same hit with its price is written.
    assert dsh.record_hits([_hit()], book=book, now_ts=T0) == 1


def test_one_standing_signal_is_one_row_however_often_it_is_swept(book):
    assert dsh.record_hits([_hit()], book=book, now_ts=T0) == 1
    assert dsh.record_hits([_hit()], book=book, now_ts=T0 + 900) == 0
    # The other side, and another symbol, are their own signals.
    assert dsh.record_hits([_hit(side="bearish"), _hit("ETH/USDT")], book=book,
                           now_ts=T0 + 900) == 2
    assert len(_rows(book)) == 3
    assert book.has_live_row("SOL/USDT", "LONG") and not book.has_live_row("BTC/USDT", "LONG")


def test_a_closed_row_no_longer_blocks_the_next_signal(book):
    h = _hit()
    dsh.record_hits([h], book=book, now_ts=T0)
    book.update({"SOL/USDT": {"last": h["entry"] - 0.01}}, now_ts=T0 + 60)      # fills
    book.update({"SOL/USDT": {"last": h["stop_loss"] - 0.01}}, now_ts=T0 + 120)  # stops
    (row,) = _rows(book)
    assert row["status"] == "closed" and row["outcome"] == "sl" and row["r"] == -1.0
    assert not book.has_live_row("SOL/USDT", "LONG")
    assert dsh.record_hits([_hit()], book=book, now_ts=T0 + 180) == 1


def test_the_merged_timeframe_is_the_rows_group(book):
    dsh.record_hits([_hit(tf="90m+4h")], book=book, now_ts=T0)
    assert _rows(book)[0]["gates"] == ["DEEPSCAN:90m+4h"]


def test_the_deep_scan_ledger_is_not_the_gate_ledger():
    assert dsh.DEEPSCAN_SHADOW is not shadow_book.SHADOW_BOOK
    assert dsh.DEEPSCAN_SHADOW.state_file != shadow_book.SHADOW_BOOK.state_file
    assert dsh.DEEPSCAN_SHADOW.state_file.endswith("shadow_book_deepscan.json")
    # Same state directory, so the same backup and the same test cleanup.
    import os
    assert os.path.dirname(dsh.DEEPSCAN_SHADOW.state_file) == os.path.dirname(
        shadow_book.SHADOW_BOOK.state_file)


def test_a_gate_rejected_row_still_carries_no_source(tmp_path):
    from types import SimpleNamespace
    gate_book = ShadowBook(state_file=str(tmp_path / "gates.json"))
    idea = SimpleNamespace(id="TI-1", asset="SOL/USDT", direction=SimpleNamespace(value="LONG"),
                           entry_price=100.0, stop_loss=98.0, take_profit=104.0,
                           strategy_type="swing")
    row = gate_book.record_rejection(idea, ["TAKER_3BAR: x"], "x", ref_price=101.0, now_ts=T0)
    assert "source" not in row


def test_the_scanner_ticks_both_ledgers_each_in_its_own_try():
    """Source shape: the tick is one line a ledger, and a fault in the gate
    ledger's tick must not skip Deep Scan's (nor the reverse)."""
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "bot" / "core" / "market_scanner.py").read_text(
        encoding="utf-8")
    tries = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Try)]

    def updates(node):
        return {ast.unparse(c.func) for c in ast.walk(node) if isinstance(c, ast.Call)
                and ast.unparse(c.func).endswith(".update")
                and "SHADOW" in ast.unparse(c.func)}

    owning = [updates(t) for t in tries if updates(t)]
    assert {"SHADOW_BOOK.update"} in owning and {"DEEPSCAN_SHADOW.update"} in owning

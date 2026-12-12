"""An optional gate on the signal board: no LONG call while its 4h trend is down.

OFF unless `BOARD_LONG_TREND_GATE_ENABLED` is a true word, and while it is off
`publish_signals` publishes exactly what it is handed and nothing reads a
candle. On, a LONG row whose market's 4h trend (the v2.1 recipe's EMA20
against EMA50 on closed 4h bars) is short is neither recorded in the outcome
ledger nor sent to the website. A SHORT row is never gated, and a LONG row
whose trend was not read is published: the gate withholds a call on a
reading, never on its absence.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import logging
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import bot.core.board_trend_gate as gate
import bot.core.signal_outcomes as so
from bot.core.v21 import recipe

ROOT = Path(__file__).resolve().parents[1]
FOUR_H = recipe.FOUR_HOUR_MS
NOW = 1_765_000_000_000 // FOUR_H * FOUR_H + 3_600_000   # an hour into a 4h bar


def _row(key, symbol, direction):
    return {"signal_key": key, "symbol": symbol, "direction": direction,
            "entry_price": 100.0, "stop_loss": 95.0, "take_profit": 110.0,
            "status": "NEW", "created_at": "2026-12-10T01:00:00+00:00"}


def _idea(direction):
    from bot.utils.models import Direction, TradeIdea
    long = direction == Direction.LONG
    return TradeIdea(asset="BTC/USDT", direction=direction, entry_price=100.0,
                     stop_loss=95.0 if long else 105.0, take_profit=110.0 if long else 90.0,
                     confidence=0.7, reasoning="r")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "signal_outcomes.json"
    monkeypatch.setattr(so, "ledger_path", lambda: path)
    monkeypatch.setattr(gate, "_READ", {})
    monkeypatch.setattr(gate, "_now_ms", lambda: NOW)
    monkeypatch.delenv(gate.FLAG, raising=False)
    return path


def _on(monkeypatch):
    monkeypatch.setenv(gate.FLAG, "true")


def _read(market, side, why="", bar_ms=NOW):
    gate._READ[market] = (bar_ms // FOUR_H, side, why)


def _recorded(path):
    return set(json.loads(path.read_text())["signals"]) if path.exists() else set()


def _publish(rows):
    sent: list = []
    so.publish_signals(rows, sync_fn=sent.append)
    return [r["signal_key"] for batch in sent for r in batch]


# ── off by default ────────────────────────────────────────────────────────────

def test_the_gate_is_off_unless_the_flag_is_a_true_word(ledger, monkeypatch):
    assert gate.gate_on() is False
    for word in ("false", "0", "no", "", "maybe"):
        monkeypatch.setenv(gate.FLAG, word)
        assert gate.gate_on() is False, word
    for word in ("true", "1", "yes"):
        monkeypatch.setenv(gate.FLAG, word)
        assert gate.gate_on() is True, word


def test_off_a_long_in_a_down_trend_is_published_and_recorded(ledger):
    _read("BTC", recipe.SHORT)
    assert _publish([_row("L", "BTC/USDT", "LONG")]) == ["L"]
    assert _recorded(ledger) == {"L"}


def test_off_prepare_reads_nothing(ledger):
    def no_read(*a, **k):
        raise AssertionError("a candle was read with the gate off")
    engine = NS(scanner=NS(_get_futures_exchange=no_read))
    asyncio.run(gate.prepare(engine, [_row("L", "BTC/USDT", "LONG")], now_ms=NOW))
    assert gate._READ == {}


# ── on: what the board publishes ──────────────────────────────────────────────

def test_on_a_long_in_a_down_trend_is_neither_recorded_nor_sent(ledger, monkeypatch, caplog):
    _on(monkeypatch)
    _read("BTC", recipe.SHORT)
    _read("ETH", recipe.LONG)
    rows = [_row("L-1", "BTC/USDT", "LONG"), _row("S-1", "BTC/USDT", "SHORT"),
            _row("L-2", "ETH", "LONG")]
    with caplog.at_level(logging.INFO, logger=gate.logger.name):
        sent = _publish(rows)
    assert sent == ["S-1", "L-2"]
    assert _recorded(ledger) == {"S-1", "L-2"}
    assert "1 LONG call(s) held off the board" in caplog.text and "BTC (L-1)" in caplog.text


def test_on_a_short_is_never_gated_whatever_the_trend(ledger, monkeypatch):
    _on(monkeypatch)
    _read("BTC", recipe.LONG)
    _read("ETH", recipe.SHORT)
    assert _publish([_row("S1", "BTC/USDT", "SHORT"), _row("S2", "ETH/USDT", "SHORT")]) \
        == ["S1", "S2"]


def test_on_a_long_with_the_trend_is_published(ledger, monkeypatch):
    _on(monkeypatch)
    _read("BTC", recipe.LONG)
    verdict = gate.judge([_row("L", "BTC/USDT", "LONG")], NOW)
    assert (verdict.held, verdict.unread) == ([], [])
    assert _publish([_row("L", "BTC/USDT", "LONG")]) == ["L"]


def test_on_a_batch_the_gate_empties_sends_nothing(ledger, monkeypatch):
    _on(monkeypatch)
    _read("BTC", recipe.SHORT)
    assert _publish([_row("L", "BTC/USDT", "LONG")]) == []
    assert _recorded(ledger) == set()


@pytest.mark.parametrize("reading, why", [
    ((None, "TimeoutError"), "its 4h trend could not be read (TimeoutError)"),
    ((None, ""), "its 4h trend names no side"),
    (None, "its 4h trend was not read for this 4h bar"),
])
def test_on_a_long_whose_trend_is_not_a_reading_is_published_and_said(
        ledger, monkeypatch, caplog, reading, why):
    _on(monkeypatch)
    if reading is not None:
        _read("BTC", reading[0], reading[1])
    verdict = gate.judge([_row("L", "BTC/USDT", "LONG")], NOW)
    assert verdict.held == [] and verdict.unread == [("L", "BTC", why)]
    with caplog.at_level(logging.WARNING, logger=gate.logger.name):
        assert _publish([_row("L", "BTC/USDT", "LONG")]) == ["L"]
    assert "1 LONG call(s) published with no 4h trend reading" in caplog.text
    assert f"BTC (L): {why}" in caplog.text


def test_on_a_reading_from_an_earlier_4h_bar_is_not_used(ledger, monkeypatch):
    _on(monkeypatch)
    _read("BTC", recipe.SHORT, bar_ms=NOW - FOUR_H)
    verdict = gate.judge([_row("L", "BTC/USDT", "LONG")], NOW)
    assert verdict.held == []
    assert verdict.unread == [("L", "BTC", "its 4h trend was not read for this 4h bar")]
    _read("BTC", recipe.SHORT)
    assert gate.judge([_row("L", "BTC/USDT", "LONG")], NOW).held == [("L", "BTC", gate.DOWN_WHY)]


def test_a_gate_fault_publishes_every_row(ledger, monkeypatch):
    _on(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(gate, "judge", boom)
    assert _publish([_row("L", "BTC/USDT", "LONG")]) == ["L"]


# ── on: reading the trend before the publish ──────────────────────────────────

class _Reads:
    """Stands in for `strategy_scan.read_trends`, recording what it was asked."""

    def __init__(self, sides=None, unread=None):
        self.sides, self.unread, self.asked = sides or {}, unread or {}, []

    async def __call__(self, exchange, symbols, now_ms, *, timeout_s):
        self.asked.append((exchange, list(symbols), now_ms, timeout_s))
        return ({s: self.sides[s] for s in symbols if s in self.sides},
                {s: self.unread[s] for s in symbols if s in self.unread})


def _engine():
    async def exchange():
        return "futures-exchange"
    return NS(scanner=NS(_get_futures_exchange=exchange))


def test_prepare_reads_the_long_markets_once_per_4h_bar(ledger, monkeypatch):
    import bot.core.strategy_scan as ss
    _on(monkeypatch)
    reads = _Reads(sides={"BTC": recipe.SHORT, "ETH": None}, unread={"SOL": "TimeoutError"})
    monkeypatch.setattr(ss, "read_trends", reads)
    rows = [_row("1", "BTC/USDT", "LONG"), _row("2", "BTC", "LONG"),
            _row("3", "ETH/USDT", "LONG"), _row("4", "SOL/USDT", "LONG"),
            _row("5", "XRP/USDT", "SHORT")]
    asyncio.run(gate.prepare(_engine(), rows, now_ms=NOW))
    assert reads.asked == [("futures-exchange", ["BTC", "ETH", "SOL"], NOW, gate.READ_TIMEOUT_S)]
    assert gate._READ["BTC"] == (NOW // FOUR_H, recipe.SHORT, "")
    assert gate._READ["ETH"] == (NOW // FOUR_H, None, "")
    assert gate._READ["SOL"] == (NOW // FOUR_H, None, "TimeoutError")
    # Later in the same bar: a definite side is kept; no side and unread are asked again.
    asyncio.run(gate.prepare(_engine(), rows, now_ms=NOW + 60_000))
    assert reads.asked[-1][1] == ["ETH", "SOL"]
    # The next bar reads everything again, and keeps no reading of the last one.
    asyncio.run(gate.prepare(_engine(), rows, now_ms=NOW + FOUR_H))
    assert reads.asked[-1][1] == ["BTC", "ETH", "SOL"]
    assert {v[0] for v in gate._READ.values()} == {(NOW + FOUR_H) // FOUR_H}


def test_prepare_takes_the_engines_ideas_as_they_are(ledger, monkeypatch):
    import bot.core.strategy_scan as ss
    from bot.utils.models import Direction
    _on(monkeypatch)
    reads = _Reads(sides={"BTC": recipe.SHORT})
    monkeypatch.setattr(ss, "read_trends", reads)
    asyncio.run(gate.prepare(_engine(), [_idea(Direction.LONG), _idea(Direction.SHORT)],
                             now_ms=NOW))
    assert [a[1] for a in reads.asked] == [["BTC"]]
    asyncio.run(gate.prepare(_engine(), [_idea(Direction.SHORT)], now_ms=NOW + FOUR_H))
    assert len(reads.asked) == 1, "a batch with no LONG reads nothing"


def test_prepare_never_raises(ledger, monkeypatch, caplog):
    _on(monkeypatch)

    async def down():
        raise ConnectionError("venue")
    with caplog.at_level(logging.WARNING, logger=gate.logger.name):
        asyncio.run(gate.prepare(NS(scanner=NS(_get_futures_exchange=down)),
                                 [_row("L", "BTC/USDT", "LONG")], now_ms=NOW))
    assert gate._READ == {}
    assert "ConnectionError" in caplog.text and "venue" not in caplog.text


def test_read_trends_takes_the_callers_bound(monkeypatch):
    import bot.core.strategy_scan as ss

    async def slow(*a, **k):
        await asyncio.sleep(5)
        return ()
    monkeypatch.setattr("bot.core.v21.feed.read_series", slow)
    sides, unread = asyncio.run(ss.read_trends(object(), ["BTC"], NOW, timeout_s=0.05))
    assert (sides, unread) == ({}, {"BTC": "TimeoutError"})
    default = inspect.signature(ss.read_trends).parameters["timeout_s"].default
    assert default == ss.SCAN_TIMEOUT_S, "the scan door's own bound is unchanged"


# ── the producers ─────────────────────────────────────────────────────────────

def test_the_engines_publish_step_is_gated(ledger, monkeypatch):
    import bot.core.agent_feed as af
    from bot.core.engine import RuneClawEngine
    from bot.utils import website_sync
    from bot.utils.models import Direction
    _on(monkeypatch)
    _read("BTC", recipe.SHORT)
    sent: list = []
    monkeypatch.setattr(website_sync, "sync_signals_in_background", sent.append)
    monkeypatch.setattr(af.FEED, "emit", lambda kind, **kw: None)
    long_btc, short_btc = _idea(Direction.LONG), _idea(Direction.SHORT)
    RuneClawEngine._publish_engine_ideas(NS(_outcome_regime=lambda s: ""), [long_btc, short_btc])
    assert [r["signal_key"] for batch in sent for r in batch] == [short_btc.id]
    assert _recorded(ledger) == {short_btc.id}


def test_the_scan_push_reads_the_trend_then_publishes_through_the_gate(ledger, monkeypatch):
    import bot.core.strategy_scan as ss
    from bot.skills import scan_skill
    from bot.utils import website_sync
    _on(monkeypatch)
    reads = _Reads(sides={"BTC": recipe.SHORT, "ETH": recipe.LONG})
    monkeypatch.setattr(ss, "read_trends", reads)
    sent: list = []
    monkeypatch.setattr(website_sync, "sync_signals_in_background", sent.append)
    monkeypatch.setattr(website_sync, "sync_scan_in_background", lambda payload: None)
    card = {"entry": 100.0, "stop_loss": 95.0, "tp1": 110.0}
    payload = {"timestamp": "2026-12-10 01:00 UTC", "entry_cards": [
        {"symbol": "BTC", "direction": "LONG", **card},
        {"symbol": "ETH", "direction": "LONG", **card},
    ]}
    asyncio.run(scan_skill._push_scan([], _engine(), payload=payload))
    assert [a[1] for a in reads.asked] == [["BTC", "ETH"]]
    assert [r["symbol"] for batch in sent for r in batch] == ["ETH"]


def test_the_scan_push_off_is_the_push_it_was(ledger, monkeypatch):
    from bot.skills import scan_skill
    pushed = []
    monkeypatch.setattr(scan_skill, "_push_scan_to_dashboard",
                        lambda results, engine, payload=None: pushed.append((results, payload)))
    monkeypatch.setattr(scan_skill, "_build_scan_payload",
                        lambda *a: (_ for _ in ()).throw(AssertionError("built a payload")))
    asyncio.run(scan_skill._push_scan(["r"], NS()))
    assert pushed == [(["r"], None)]


#: The two sync steps a board publish goes through, one per producer.
STEPS = ("_publish_engine_ideas", "_push_scan_to_dashboard")


def _callers():
    """``{(file, function): [call, ...]}`` for every function in bot/ that
    calls one of the steps, read off the AST (a comment naming one is not a
    call)."""
    out: dict = {}
    for path in sorted((ROOT / "bot").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name in STEPS:
                continue
            calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                     and getattr(n.func, "attr", getattr(n.func, "id", None)) in STEPS]
            if calls:
                out[(str(path.relative_to(ROOT)), fn)] = calls
    return out


def test_every_caller_of_a_board_publish_reads_the_trend_first():
    """Both producers publish through a sync step, which cannot read a candle.
    Every function that calls one must await the gate's `prepare` before it,
    or the gate answers every LONG as unread and publishes it."""
    callers = _callers()
    assert sorted((rel, fn.name) for rel, fn in callers) == [
        ("bot/core/engine.py", "_force_scan_locked"),
        ("bot/core/engine.py", "_tick"),
        ("bot/skills/scan_skill.py", "_push_scan"),
    ]
    for (rel, fn), calls in callers.items():
        assert isinstance(fn, ast.AsyncFunctionDef), f"{rel}:{fn.name}"
        prepares = [n.value for n in ast.walk(fn) if isinstance(n, ast.Await)
                    and isinstance(n.value, ast.Call)
                    and isinstance(n.value.func, ast.Attribute)
                    and n.value.func.attr == "prepare"
                    and getattr(n.value.func.value, "id", "") == "board_trend_gate"]
        assert prepares, f"{rel}:{fn.name} publishes without reading the trend first"
        for call in calls:
            assert any(p.lineno < call.lineno for p in prepares), f"{rel}:{fn.name}"

"""Build the pattern-feed fixtures the tests and the PR screenshots read.

    python3 tests/fixtures/patterns/build_fixtures.py

writes ``signals.valid.json`` and ``results.valid.json`` beside this file, and
``web_feed.json`` / ``web_scoreboard.json``: the bridge's answers for that store,
which the website's Node tests read. The output is deterministic: the same bytes every run, so a diff in the fixtures
is a diff in this builder.

The files are in the shape the strategy-lab producer writes
(``docs/patterns-feed.md``): four signals with 40 closed candles each, drawn
from pattern waypoints so a card shows a recognisable flag, head & shoulders
or swing stack, and three forward paper trades. Nothing in ``bot/`` or
``app/`` writes these files; this builder writes only beside itself.

The prices are placeholders on an arbitrary scale. A card never prints one:
it draws every level in R from the entry.
"""
from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
H4 = 4 * 3600 * 1000
D1 = 6 * H4
GENERATED_AT = 1797163230000          # 2026-12-13T12:00:30Z
CANDLE_CLOSE = 1797163200000          # 2026-12-13T12:00:00Z
RULES_SHA256 = "3e55ae68" + "0" * 48 + "0becf748"
N_CANDLES = 40

Waypoint = Tuple[float, float, Optional[str]]


def _wp(points: Sequence[Sequence]) -> List[Waypoint]:
    return [(float(p[0]), float(p[1]), p[2] if len(p) > 2 else None) for p in points]


def _interp(wp: List[Waypoint], x: float) -> float:
    for a, b in zip(wp, wp[1:]):
        if a[0] <= x <= b[0]:
            return a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0])
    return wp[-1][1]


def _bars(seed: str, wp: List[Waypoint], xb: int, entry: float, unit: float, direction: int,
          bounds: Sequence[Tuple[int, int, Callable[[float], float], Callable[[float], float]]] = (),
          vol_high: Sequence[Tuple[int, int, float]] = (), confirmed: bool = True,
          breakout: bool = True) -> Tuple[list, list]:
    """Pattern-space bars 0..xb (xb is the decision candle) and their volumes."""
    rng = random.Random(seed)
    pivots = {int(x): (y, t) for x, y, t in wp if t}
    bars = []
    prev = None
    for x in range(xb):
        y = _interp(wp, x)
        c = y + (rng.random() - 0.5) * 3.0
        o = prev if prev is not None else y + (rng.random() - 0.5) * 3.0
        for x0, x1, up, lo in bounds:
            if x0 <= x <= x1:
                c = min(max(c, lo(x) + 0.4), up(x) - 0.4)
                o = min(max(o, lo(x) + 0.4), up(x) - 0.4)
        h = max(o, c) + 0.3 + rng.random()
        lo_ = min(o, c) - 0.3 - rng.random()
        for x0, x1, up, lo in bounds:
            if x0 <= x <= x1:
                h, lo_ = min(h, up(x)), max(lo_, lo(x))
        if x in pivots:
            py, kind = pivots[x]
            if kind == "h":
                o, c = min(o, py - 0.6), min(c, py - 0.9)
                h = py
            else:
                o, c = max(o, py + 0.6), max(c, py + 0.9)
                lo_ = py
        bars.append([o, max(h, o, c), min(lo_, o, c), c])
        prev = c
    if breakout:
        o, c = entry - direction * 0.15 * unit, entry + direction * 0.3 * unit
    else:
        o, c = prev, entry + direction * 0.05 * unit
    bars.append([o, max(o, c) + 0.12 * unit, min(o, c) - 0.12 * unit, c])
    vol = [0.2 + rng.random() * 0.14 for _ in bars]
    for x0, x1, level in vol_high:
        for x in range(x0, x1 + 1):
            vol[x] = level * (0.78 + rng.random() * 0.3)
    vol[xb] = 1.0 if confirmed else 0.28
    return bars, vol


def _signal(sid: str, pattern: str, direction: str, symbol: str, timeframe: str, decision: int,
            entry_kind: str, targets_r: List[float], confirmed: bool, status: str,
            wp: List[Waypoint], xb: int, E: float, S: float, base: float, step: float,
            bounds=(), vol_high=(), lines=(), labels=()) -> dict:
    sign = 1 if direction == "long" else -1
    # A short is the y-mirror of the long geometry, as the rulebook defines it.
    fy = (lambda y: y) if sign == 1 else (lambda y: 100.0 - y)
    wp_d = [(x, fy(y), (t if sign == 1 else {"h": "l", "l": "h"}.get(t or "", None))) for x, y, t in wp]
    bounds_d = [(x0, x1, (up if sign == 1 else (lambda x, lo=lo: fy(lo(x)))),
                 (lo if sign == 1 else (lambda x, up=up: fy(up(x))))) for x0, x1, up, lo in bounds]
    Ed, Sd = fy(E), fy(S)
    unit = abs(Ed - Sd)
    bars, vol = _bars(sid, wp_d, xb, Ed, unit, sign, bounds_d, vol_high, confirmed,
                      breakout=(entry_kind == "breakout"))
    tf_ms = {"4h": H4, "1d": D1}[timeframe]
    pad = N_CANDLES - len(bars)
    rng = random.Random(sid + "-pad")
    lead: list = []
    level = bars[0][0]
    for _ in range(pad):
        o = level + (rng.random() - 0.5) * 2.0
        c = o + (rng.random() - 0.5) * 2.4
        lead.append([o, max(o, c) + 0.4 + rng.random() * 0.6, min(o, c) - 0.4 - rng.random() * 0.6, c])
        level = c
    # Ease the lead-in into the pattern's first bar.
    shift = bars[0][0] - lead[-1][3]
    lead = [[v + shift * (i + 1) / pad for v in row] for i, row in enumerate(lead)]
    lead_vol = [0.18 + rng.random() * 0.14 for _ in lead]
    all_bars, all_vol = lead + bars, lead_vol + vol
    first_open = decision - N_CANDLES * tf_ms

    def price(y: float) -> float:
        return round(base + y * step, 2)

    def ts_of(x: float) -> int:
        return first_open + int(round(x + pad)) * tf_ms

    candles = []
    for i, (row, v) in enumerate(zip(all_bars, all_vol)):
        o, h, lo_, c = (price(val) for val in row)
        candles.append([first_open + i * tf_ms, o, max(h, o, c), min(lo_, o, c), c, round(v * 1000, 1)])
    entry, stop = price(Ed), price(Sd)
    u = abs(entry - stop)
    targets = [round(entry + sign * r * u, 2) for r in targets_r]
    out_lines = [{"points": [[ts_of(a[0]), price(fy(a[1]))], [ts_of(b[0]), price(fy(b[1]))]],
                  "style": style, "tone": tone} for (a, b, style, tone) in lines]
    out_pivots = [{"ts": ts_of(x), "price": price(fy(y)), "label": (label if sign == 1 else mirror)}
                  for (x, y, label, mirror) in labels]
    return {
        "id": sid, "pattern": pattern, "direction": direction, "symbol": symbol,
        "timeframe": timeframe, "decision_close_ts": decision, "entry_kind": entry_kind,
        "entry": entry, "stop": stop, "targets": targets, "targets_r": targets_r,
        "volume_confirmed": confirmed, "candles": candles, "lines": out_lines,
        "pivots": out_pivots, "status": status,
    }


def _flag() -> dict:
    def U(x: float) -> float:
        return 60 - 0.55 * (x - 13)

    def L(x: float) -> float:
        return U(x) - 9
    xb = 19
    return _signal(
        "pat-20261213T1200Z-btc-flag", "flag", "long", "BTC/USDT", "4h", CANDLE_CLOSE,
        "breakout", [1.2, 2.1, 3.4], True, "open",
        _wp([[0, 28], [2, 25], [4, 27], [6, 24, "l"], [13, 60, "h"], [15, L(15), "l"],
             [16, U(16), "h"], [17, L(17), "l"], [18, 52]]),
        xb, U(xb), L(17), 90000.0, 60.0,
        bounds=[(13, 18, U, L)], vol_high=[(7, 13, 0.9)],
        lines=[((13, U(13)), (xb, U(xb)), "solid", "cyan"), ((13, L(13)), (xb, L(xb)), "solid", "cyan"),
               ((6, 24), (13, 60), "dash", "muted")],
        labels=[(9, 42, "POLE", "POLE")])


def _head_shoulders() -> dict:
    def neck(x: float) -> float:
        return 58 + (56 - 58) * (x - 11) / 10
    xb = 30
    return _signal(
        "pat-20261213T0800Z-eth-hs", "head_shoulders", "short", "ETH/USDT", "4h", CANDLE_CLOSE - H4,
        "breakout", [1.2, 2.1, 3.4], True, "open",
        _wp([[0, 70], [1, 78, "h"], [6, 40, "l"], [11, 58, "h"], [16, 28, "l"], [21, 56, "h"],
             [26, 41, "l"], [29, 52]]),
        xb, neck(xb), 41, 3000.0, 4.0, vol_high=[(3, 7, 0.8)],
        lines=[((11, 58), (xb, neck(xb)), "solid", "amber")],
        labels=[(6, 40, "LS", "LS"), (16, 28, "HEAD", "HEAD"), (26, 41, "RS", "RS"),
                (15, neck(15), "NECKLINE", "NECKLINE")])


def _ict() -> dict:
    grab, top = 30.0, 76.0
    leg = top - grab
    ote_top, ote_bot = top - 0.62 * leg, top - 0.79 * leg
    E, S, xb = (ote_top + ote_bot) / 2, grab - 3, 27
    return _signal(
        "pat-20261213T0400Z-btc-ict", "ict_swing_stack", "long", "BTC/USDT", "4h", CANDLE_CLOSE - 2 * H4,
        "entry_zone", [2.0, 3.0, 4.0], False, "open",
        _wp([[0, 64], [3, 52], [6, 41], [10, grab, "l"], [13, 46], [16, 62], [20, top, "h"],
             [23, 58], [26, E + 1.5]]),
        xb, E, S, 90000.0, 60.0, vol_high=[(13, 17, 0.8)],
        lines=[((1, 36), (24, 36), "dash", "amber"), ((12, 52), (17, 52), "dash", "muted")],
        labels=[(3, 36, "W/M KEY LEVEL", "W/M KEY LEVEL"), (10, grab, "LIQUIDITY GRAB", "LIQUIDITY GRAB"),
                (15, 52, "H4 CISD", "H4 CISD"), (20, top, "SWING HIGH", "SWING LOW"),
                (19, ote_top, "H1 FVG · OTE", "H1 FVG · OTE")])


def _double_closed() -> dict:
    xb = 26
    return _signal(
        "pat-20261212T0000Z-eth-double", "double", "long", "ETH/USDT", "1d", 1797033600000,
        "breakout", [1.2, 2.1, 3.4], True, "closed",
        _wp([[0, 80], [3, 78, "h"], [8, 38, "l"], [14, 58, "h"], [20, 39, "l"], [24, 52], [25, 56]]),
        xb, 58, 38, 3000.0, 4.0, vol_high=[(4, 8, 0.8)],
        labels=[(8, 38, "LOW 1", "HIGH 1"), (20, 39, "LOW 2", "HIGH 2"),
                (17, 58, "MIDDLE PEAK", "MIDDLE TROUGH")])


def signals_doc() -> dict:
    return {
        "schema_version": 1,
        "generated_at": GENERATED_AT,
        "rules_sha256": RULES_SHA256,
        "gate": {"status": "pending", "report_ref": "lab/reports/chart_ict/gate-pending.md",
                 "checked_at": None},
        "candle_close_ts": CANDLE_CLOSE,
        "signals": [_flag(), _head_shoulders(), _ict(), _double_closed()],
    }


def results_doc() -> dict:
    day = 1797120000000  # 2026-12-13T00:00:00Z
    return {
        "schema_version": 1,
        "trades": [
            {"signal_id": "pat-20261212T0000Z-eth-double", "pattern": "double", "direction": "long",
             "symbol": "ETH/USDT", "opened_ts": day, "closed_ts": day + 2 * H4,
             "outcome": "tp2", "net_r": 2.04},
            {"signal_id": "pat-20261212T2000Z-btc-wedge", "pattern": "wedge", "direction": "short",
             "symbol": "BTC/USDT", "opened_ts": day, "closed_ts": day + H4,
             "outcome": "stop", "net_r": -1.06},
            {"signal_id": "pat-20261212T1600Z-eth-range", "pattern": "range", "direction": "long",
             "symbol": "ETH/USDT", "opened_ts": day + H4, "closed_ts": day + 2 * H4,
             "outcome": "expired", "net_r": 0.0},
        ],
    }


#: The clock the web fixtures are read at: one minute after the feed was written.
READ_AT = GENERATED_AT + 60_000


def bridge_answers() -> Tuple[dict, dict]:
    """What the bridge answers for this store at :data:`READ_AT`:
    ``GET /chartpatterns/feed`` and ``GET /chartpatterns/scoreboard``.

    Written to ``web_feed.json`` and ``web_scoreboard.json`` for the website's
    tests, which cannot run the bridge; ``tests/test_pattern_card_parity.py``
    asserts the committed files are still exactly these answers, so the two
    cannot drift. The store is a temporary directory, never ``data/``."""
    import asyncio
    import os
    import shutil
    import sys
    import tempfile

    root = str(HERE.parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from bot.api import patterns as bridge
    from bot.patterns import feed

    tmp = tempfile.mkdtemp(prefix="pattern-fixtures-")
    before = os.environ.get("RUNECLAW_STATE_DIR")
    clock = feed._now_ms
    try:
        os.environ["RUNECLAW_STATE_DIR"] = tmp
        store = Path(tmp) / "patterns"
        store.mkdir()
        (store / "signals.json").write_text(json.dumps(signals_doc()), encoding="utf-8")
        (store / "results.json").write_text(json.dumps(results_doc()), encoding="utf-8")
        feed._now_ms = lambda: READ_AT  # type: ignore[assignment]
        return asyncio.run(bridge.patterns_feed()), asyncio.run(bridge.patterns_scoreboard())
    finally:
        feed._now_ms = clock  # type: ignore[assignment]
        if before is None:
            os.environ.pop("RUNECLAW_STATE_DIR", None)
        else:
            os.environ["RUNECLAW_STATE_DIR"] = before
        shutil.rmtree(tmp, ignore_errors=True)


def dump(doc: dict) -> str:
    return json.dumps(doc, indent=1, sort_keys=False, ensure_ascii=False) + "\n"


def main() -> None:
    for name, doc in (("signals.valid.json", signals_doc()), ("results.valid.json", results_doc())):
        (HERE / name).write_text(json.dumps(doc, indent=1, sort_keys=False) + "\n", encoding="utf-8")
    web_feed, web_board = bridge_answers()
    (HERE / "web_feed.json").write_text(dump(web_feed), encoding="utf-8")
    (HERE / "web_scoreboard.json").write_text(dump(web_board), encoding="utf-8")


if __name__ == "__main__":
    main()

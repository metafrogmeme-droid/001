#!/usr/bin/env python3
"""Build the 90m golden fixture. Run by hand, never by a test and never in CI.

    python3 -I tests/build_v21_90m_golden.py --checker /path/to/rcbot_check.py \\
        --data /path/to/csv-candles --out /tmp/golden_rcbot_90m.json

``tests/test_v21_90m_parity.py`` compares ``bot/core/v21_90m`` with what the
live checker returns. The checker (``rcbot_check.py``, mode ``90m_ib``) lives
on the live host, not in this repository, so its answers are recorded once
into ``tests/fixtures/v21_90m/golden_rcbot_90m.json`` and the test reads them.

This script imports the checker from the path given (no code of it is copied
here) and, for each pair, replays what ``check_symbol`` does at a chosen 15m
close: the last 400 closed 15m candles as UTC 90m buckets with the forming
one, the UT Bot, the chop-gate slope on the closed bars, the 4h trend on the
last 120 closed 4h candles, and the first close of the side. Candles come
from CSV files ``<SYMBOL>_15m.csv`` and ``<SYMBOL>_4H.csv`` (``ts,o,h,l,c,v``
per line). It sends nothing anywhere and reads no account.

Cases are picked where the side changes and the gate lets it through, where
the gate holds it, and where nothing changes. The committed fixture was
built by the checker's owner with the same rules; its md5 is pinned in the
parity test, so a rebuilt file is a new fixture, reviewed as one.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

PAIRS = ("BTCUSDT", "ETHUSDT", "SUIUSDT", "DOTUSDT", "ZECUSDT")
QUARTER_MS = 15 * 60 * 1000
FOUR_HOUR_MS = 4 * 3600 * 1000
KEEP_15M, KEEP_4H = 1300, 220      # candles stored per pair
WINDOW_15M, WINDOW_4H = 400, 120   # what the checker looks at


def load_checker(path: Path):
    spec = importlib.util.spec_from_file_location("rcbot_check", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_rows(data: Path, symbol: str, interval: str) -> list[list]:
    with (data / f"{symbol}_{interval}.csv").open(encoding="utf-8") as handle:
        return sorted([int(r[0]), *(float(x) for x in r[1:6])] for r in csv.reader(handle))


def answer(rc, symbol: str, c15: list[dict], c4: list[dict], now_ms: int) -> dict:
    window = [c for c in c15 if c["ts"] + QUARTER_MS <= now_ms][-WINDOW_15M:]
    trend = [c for c in c4 if c["ts"] + FOUR_HOUR_MS <= now_ms][-WINDOW_4H:]
    bars = rc.resample_15m_to_90m(window, now_ms, include_forming=True)
    htf = rc.compute_htf_bias(trend)
    sig = rc.compute_ut_bot(bars, keyvalue=rc.KV, atrperiod=rc.ATR_PERIOD)
    slope = rc.compute_slope(bars)
    forming = [c for c in window if c["ts"] >= bars[-1]["ts"]]
    seen, age = rc.flip_first_seen(bars, forming, bars[-1]["ts"], sig["bias"], now_ms)
    return {
        "symbol": symbol, "now_ms": now_ms, "n15": len(window), "n4h": len(trend), "n90": len(bars),
        "last_bar_ts": sig["last_bar_ts"], "last_bar_closed": bool(sig["last_bar_closed"]),
        "last_close": sig["last_close"], "atr14": sig["atr14"], "trailing_stop": sig["trailing_stop"],
        "bias": sig["bias"], "slope": slope, "gate_holds_at_0_15": bool(rc.gate_holds(slope, 0.15)),
        "htf_bias": htf, "trend_mult_for_bias": 1.0 if sig["bias"] == htf else 0.5,
        "bias_first_seen_ms": seen, "bias_age_min": age,
    }


def build(rc, data: Path) -> dict:
    out: dict = {
        "_doc": "Golden vectors for the 90m_ib crypto signal, answers from rcbot_check.py.",
        "reference_constants": {"KV": rc.KV, "ATR_PERIOD": rc.ATR_PERIOD, "SLOPE_GATE": 0.15,
                                "SLOPE_EMA_LEN": rc.SLOPE_EMA_LEN, "SLOPE_LOOKBACK": rc.SLOPE_LOOKBACK},
        "series": {}, "cases": [],
    }
    for symbol in PAIRS:
        r15 = load_rows(data, symbol, "15m")[-KEEP_15M:]
        r4 = load_rows(data, symbol, "4H")[-KEEP_4H:]
        out["series"][symbol] = {"15m": r15, "4h": r4}
        c15 = [{"ts": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4]} for r in r15]
        c4 = [{"ts": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4]} for r in r4]
        picks: dict[str, list] = {"flip": [], "held": [], "steady": []}
        previous = None
        for candle in c15[WINDOW_15M:]:
            now_ms = candle["ts"] + QUARTER_MS
            try:
                case = answer(rc, symbol, c15, c4, now_ms)
            except (ValueError, RuntimeError, IndexError):
                continue
            if previous is not None and case["bias"] != previous:
                picks["held" if case["gate_holds_at_0_15"] else "flip"].append(case)
            elif len(picks["steady"]) < 400 and now_ms % (6 * QUARTER_MS) == 0:
                picks["steady"].append(case)
            previous = case["bias"]
        for kind, cases in (("flip_passes_gate", picks["flip"][-3:]),
                            ("flip_gate_hold", picks["held"][-2:]),
                            ("no_change", picks["steady"][-60::30][:2])):
            out["cases"].extend({**case, "kind": kind} for case in cases)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--checker", type=Path, required=True, help="path to rcbot_check.py")
    parser.add_argument("--data", type=Path, required=True, help="folder of <SYMBOL>_<interval>.csv")
    parser.add_argument("--out", type=Path, required=True, help="where to write the fixture")
    args = parser.parse_args(argv)
    checker_md5 = hashlib.md5(args.checker.read_bytes()).hexdigest()
    golden = build(load_checker(args.checker), args.data)
    args.out.write_text(json.dumps(golden, separators=(",", ":")), encoding="utf-8")
    kinds: dict[str, int] = {}
    for case in golden["cases"]:
        kinds[case["kind"]] = kinds.get(case["kind"], 0) + 1
    print(f"checker md5 {checker_md5}: {len(golden['cases'])} cases {kinds} -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

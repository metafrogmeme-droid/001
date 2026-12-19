"""Builds `tests/fixtures/scan_replay/synthetic_rows_and_bars.json`.

THE ROWS AND BARS ARE CONSTRUCTED, NOT RECORDED. The live ledger
(`data/shadow_book.json`) is not in this repository and the 19 Dec 2026
replay's bars are not either. This fixture is a drawing of the shape that
replay reported, so the replay ARITHMETIC has something to be held to: a
pullback that fills, one that does not, a limit that fills only because it
rested to the bar close, a stop read before a target. It is evidence of
nothing about a market, and `baseline_19dec2026` is the owner's reported
figures copied down, not something this file derived.

Five kinds of signal, each drawn as straight lines between waypoints in ATRs
from the signal close (favourable direction positive):

    shallow winner   back 0.20 ATR, then to the target
    deep loser       back 0.35 ATR and on to the stop
    deep winner      back 0.33 ATR, then to the target
    runaway          back 0.05 ATR, then gone: no limit here fills
    late shallow     back 0.20 ATR only after four hours, before the bar close

Run `python3 -m tests.scan_replay_fixture` to rewrite the file;
`tests/test_scan_replay.py` fails if the committed file is not what this
builds.
"""
from __future__ import annotations

import json
import random
from pathlib import Path

from bot.core.limit_shadow import wall_clock_spec
from bot.core.scan_replay import BAR_4H_SEC, BAR_15M_SEC, atr_4h, replay_row

PATH = Path(__file__).resolve().parent / "fixtures" / "scan_replay" / "synthetic_rows_and_bars.json"

T0 = 1_793_491_200            # 2026-11-01 00:00 UTC, on the 4h grid
LOOKBACK_BARS = 256           # sixteen closed 4h bars before the first signal
BLOCK_BARS = 64               # sixteen hours a signal
WICK = 0.01                   # of an ATR, past each bar's body

# kind -> (bars into the 4h bar the signal lands, waypoints after the signal)
KINDS = {
    "shallow_winner": (6, [(4, -0.20), (30, 1.60)]),
    "deep_loser": (11, [(5, -0.35), (28, -1.15)]),
    "deep_winner": (6, [(5, -0.33), (34, 1.60)]),
    "runaway": (15, [(3, -0.05), (26, 1.60)]),
    "late_shallow": (1, [(14, -0.05), (23, -0.20), (48, 1.60)]),
}
# Eight signals a symbol, three symbols. Gates are labels for `ledger_counts`
# to group by; they say nothing about which gate would refuse such a trade.
PLAN = ["shallow_winner", "deep_loser", "shallow_winner", "deep_winner",
        "runaway", "deep_loser", "late_shallow", "shallow_winner"]
GATES = [["TAKER_3BAR"], ["TAKER_3BAR", "BID_DOMINANCE"], ["LIQUIDITY"],
         ["MTF_ALIGNMENT"], ["CONFIDENCE"], ["BID_DOMINANCE"],
         ["RISK_REWARD"], ["LIQUIDITY", "MTF_ALIGNMENT"]]
SYMBOLS = ["SYM01/USDT", "SYM02/USDT", "SYM03/USDT"]

# The 19 Dec 2026 ledger as the owner reported it. Copied, not derived.
BASELINE = {
    "source": "owner's report of data/shadow_book.json, 19 Dec 2026; not re-derived here",
    "rows": 2300, "closed": 877, "never_filled": 1123, "pending": 300,
    "tp": 180, "sl": 697, "win_rate_pct": 20.5, "total_r": -100.5,
    "gate_mean_r_of_blocked_trades": {
        "LIQUIDITY": {"n": 128, "mean_r": 0.347},
        "MTF_ALIGNMENT": {"n": 274, "mean_r": 0.04},
        "RISK_REWARD": {"n": 92, "mean_r": -0.258},
        "CONFIDENCE": {"n": 267, "mean_r": -0.164},
        "BID_DOMINANCE": {"n": 475, "mean_r": -0.147},
        "TAKER_3BAR": {"n": 482, "mean_r": -0.313},
    },
    "replay_15m": {
        "signals_with_bars": 2026, "signals_without_bars": 274,
        "recorded_entry_wall_clock": {"fill_rate_pct": 50.8, "closed": 975,
                                      "win_rate_pct": 25.3, "avg_r": 0.032, "total_r": 31.4},
        "bar_tied": {
            "0.30": {"fill_rate_pct": 64.8, "closed": 1219, "unfilled": 675,
                     "win_rate_pct": 32.4, "avg_r": 0.035, "total_r": 43.1},
            "0.25": {"fill_rate_pct": 70.4, "closed": 1333, "unfilled": 571,
                     "win_rate_pct": 36.4, "avg_r": 0.060, "total_r": 79.9},
            "0.15": {"fill_rate_pct": 82.5, "closed": 1580, "unfilled": 341,
                     "win_rate_pct": 44.5, "avg_r": 0.158, "total_r": 250.2},
        },
        "wall_clock_total_r": {"0.30": 47.7, "0.25": 82.4, "0.15": 256.5},
    },
}


def _bar(ts: int, o: float, c: float, wick: float) -> list:
    return [ts, round(o, 4), round(max(o, c) + wick, 4), round(min(o, c) - wick, 4), round(c, 4)]


def _symbol(seed: int, base: float) -> tuple[list, list]:
    rng = random.Random(seed)
    bars: list = []
    rows: list = []
    px = base
    ts = T0
    for _ in range(LOOKBACK_BARS):
        nxt = px * (1 + rng.uniform(-0.0012, 0.0012))
        bars.append(_bar(ts, px, nxt, px * 0.0004))
        px, ts = bars[-1][4], ts + BAR_15M_SEC
    for n, kind in enumerate(PLAN):
        into, waypoints = KINDS[kind]
        side = "LONG" if (n + seed) % 2 == 0 else "SHORT"
        sign = 1.0 if side == "LONG" else -1.0
        block_start = ts
        assert block_start % BAR_4H_SEC == 0
        for _ in range(into):                      # quiet bars up to the signal
            bars.append(_bar(ts, px, px, px * 0.0002))
            ts += BAR_15M_SEC
        created = block_start + into * BAR_15M_SEC + 1
        close = bars[-1][4]
        atr = atr_4h(bars, created)
        assert atr is not None
        row = {
            "id": f"SB-{seed:02d}{n:02d}", "symbol": "", "direction": side,
            "entry": round(close - sign * 0.30 * atr, 4),     # the old 0.30 ATR card
            "sl": round(close - sign * 1.00 * atr, 4),
            "tp": round(close + sign * 1.50 * atr, 4),
            "gate": GATES[n][0], "gates": GATES[n], "kind": kind,
            "created_ts": created,
        }
        done, level = 0, 0.0
        for at, to in waypoints:
            for step in range(done + 1, at + 1):
                lvl = level + (to - level) * (step - done) / (at - done)
                bars.append(_bar(ts, px, close + sign * lvl * atr, WICK * atr))
                px, ts = bars[-1][4], ts + BAR_15M_SEC
            done, level = at, to
        while ts < block_start + BLOCK_BARS * BAR_15M_SEC:
            bars.append(_bar(ts, px, px, px * 0.0002))
            ts += BAR_15M_SEC
        rows.append(row)
    return bars, rows


def build() -> dict:
    all_bars: dict = {}
    all_rows: list = []
    for i, sym in enumerate(SYMBOLS):
        bars, rows = _symbol(seed=11 + i, base=100.0 * (i + 1))
        all_bars[sym] = bars
        for row in rows:
            row["symbol"] = sym
            # The status the row would carry: the entry on record, the 4h
            # wall clock. Stamped with the replay's own arithmetic so the
            # fixture's ledger columns and its bars cannot disagree.
            got = replay_row(row, bars, wall_clock_spec(None))
            row["status"] = got["status"]
            row["outcome"] = got["exit"]
            row["r"] = None if got["r"] is None else round(got["r"], 3)
            all_rows.append(row)
    # One symbol the bars file knows nothing about: a signal with no bars is
    # its own outcome, not an unfilled limit.
    all_rows.append({
        "id": "SB-9900", "symbol": "STOCK01/USDT", "direction": "LONG",
        "entry": 50.0, "sl": 49.0, "tp": 52.0, "gate": "LIQUIDITY", "gates": ["LIQUIDITY"],
        "kind": "no_bars", "created_ts": T0 + LOOKBACK_BARS * BAR_15M_SEC + 1,
        "status": "pending", "outcome": None, "r": None})
    return {
        "about": ("CONSTRUCTED rows and bars, not a recording. See "
                  "tests/scan_replay_fixture.py. baseline_19dec2026 is the owner's "
                  "reported figures, copied."),
        "baseline_19dec2026": BASELINE,
        "bar_seconds": BAR_15M_SEC,
        "rows": all_rows,
        "bars": all_bars,
    }


def dumps(doc: dict) -> str:
    """One bar or row a line: a diff a reviewer can read."""
    head = {k: v for k, v in doc.items() if k not in ("rows", "bars")}
    out = [json.dumps(head, indent=1)[:-2] + ","]
    out.append(' "rows": [')
    out.append(",\n".join("  " + json.dumps(r, separators=(",", ":")) for r in doc["rows"]))
    out.append(' ],\n "bars": {')
    syms = []
    for sym, bars in doc["bars"].items():
        syms.append(f'  "{sym}": [\n' + ",\n".join(
            "   " + json.dumps(b, separators=(",", ":")) for b in bars) + "\n  ]")
    out.append(",\n".join(syms))
    out.append(" }\n}\n")
    return "\n".join(out)


if __name__ == "__main__":
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(dumps(build()), encoding="utf-8")
    print(f"wrote {PATH} ({PATH.stat().st_size} bytes)")

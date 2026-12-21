#!/usr/bin/env python3
"""Replay a shadow ledger on 15m bars under the scan card's fill rules.

Read-only. It places nothing and reads no live book: a ledger file and a
bars file go in, one JSON object comes out.

    python3 scripts/scan_replay.py --ledger data/shadow_book.json --bars bars.json

``--bars`` is a JSON object ``{"SYMBOL": [[ts_seconds, o, h, l, c], ...]}``
of 15m rows, ascending. A row whose symbol has no bars is reported as
``no_bars``; it is not an unfilled limit. The method, and what it cannot
tell you, is `bot/core/scan_replay.py`'s docstring.

The offsets are the three in `limit_shadow.BAR_TIED_OFFSETS`. They were
chosen after their window was read, so this prints a description of that
window. It is not a forward test and cannot pass one.

``bar_tied_realistic`` is the same three filled as `limit_shadow.REALISTIC`
fills (`limit_shadow.realistic_fill`): a touch is not a fill there. Each spec
reports its fill rate per gate (``by_gate``) and its mean R after fees
(``avg_net_r``); funding is ``unpriced``, as no prints are read here.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.core.limit_shadow import (  # noqa: E402
    BAR_TIED_OFFSETS,
    bar_tied_spec,
    realistic_fill,
    wall_clock_spec,
)
from bot.core.scan_replay import ledger_counts, replay  # noqa: E402


def load_rows(path: Path) -> list:
    """The ledger's rows: a bare list, or the ``trades`` list of the book's
    own file. Anything else is refused, not read as an empty ledger."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(doc, dict):
        doc = doc.get("trades", doc.get("rows"))
    if not isinstance(doc, list):
        raise SystemExit(f"{path}: no list of rows found (expected a list, or 'trades'/'rows')")
    return [r for r in doc if isinstance(r, dict)]


def load_bars(path: Path) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(doc, dict) and isinstance(doc.get("bars"), dict):
        doc = doc["bars"]
    if not isinstance(doc, dict):
        raise SystemExit(f"{path}: expected an object of symbol -> 15m rows")
    return doc


def report(rows: list, bars: dict) -> dict:
    return {
        "note": ("15m bars see every wick the ticker stream may miss: compare the "
                 "variants with each other, do not read any of them as a forecast."),
        "ledger": ledger_counts(rows),
        "recorded_entry_wall_clock": replay(rows, bars, wall_clock_spec(None)),
        "bar_tied": {f"{o:.2f}": replay(rows, bars, bar_tied_spec(o)) for o in BAR_TIED_OFFSETS},
        "bar_tied_realistic": {f"{o:.2f}": replay(rows, bars, realistic_fill(bar_tied_spec(o)))
                               for o in BAR_TIED_OFFSETS},
        "wall_clock": {f"{o:.2f}": replay(rows, bars, wall_clock_spec(o)) for o in BAR_TIED_OFFSETS},
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ledger", required=True, type=Path)
    ap.add_argument("--bars", required=True, type=Path)
    args = ap.parse_args(argv)
    print(json.dumps(report(load_rows(args.ledger), load_bars(args.bars)), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

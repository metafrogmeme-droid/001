"""Deep Scan's own shadow ledger: what its hits would have made.

RECORDING ONLY. Nothing here places, sizes or influences an order. A Deep
Scan hit that carries levels (`bot/core/deepscan_score.py`) is written as a
paper limit and then filled and exited off the ticker map the scanner
already fetches, by the same `ShadowBook` arithmetic as a gate-rejected
idea: a limit that fills only if price reaches it before its 4h bar close,
stop first, seven days.

A FILE OF ITS OWN, ON PURPOSE. `data/shadow_book.json` prices GATES: every
row there is a trade a gate refused, and `gate_report`, `/shadow` and the
nightly audit read it as that. A Deep Scan hit was refused by nothing, so in
that file it would be a row under a gate that does not exist, and it would
compete for the 300 live rows the gate ledger keeps. Its rows live in
`shadow_book_deepscan.json`, carry ``source: "deepscan"``, and are grouped
by the timeframe that produced them (``DEEPSCAN:4h``, ``DEEPSCAN:90m+4h``).

One standing signal is one row: a hit is not recorded again while a row for
its symbol and side is still pending or open.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Optional, Sequence

from bot.core import shadow_book
from bot.core.shadow_book import TP1_PAST_EXTREME, ShadowBook

DEEPSCAN_SOURCE = "deepscan"
DEEPSCAN_STATE_FILE = os.path.join(shadow_book._STATE_DIR, "shadow_book_deepscan.json")

DEEPSCAN_SHADOW = ShadowBook(state_file=DEEPSCAN_STATE_FILE)


def record_hits(hits: Sequence[dict], *, book: Optional[ShadowBook] = None,
                now_ts: Optional[float] = None) -> int:
    """Write each hit that carries levels to the Deep Scan ledger.

    Returns how many rows were written. A hit with no levels, or one whose
    symbol and side already has a live row, writes nothing. Never raises for
    one bad hit: it is skipped and the rest are still recorded.
    """
    book = DEEPSCAN_SHADOW if book is None else book
    written = 0
    for h in hits or ():
        side = h.get("direction")
        symbol = str(h.get("symbol") or "")
        if side not in ("LONG", "SHORT") or not symbol or h.get("no_levels"):
            continue
        if any(h.get(k) is None for k in ("entry", "stop_loss", "tp1")):
            continue
        # The price the levels were placed against. Levels with no price
        # beside them are a malformed hit, not a hit priced at zero.
        price = h.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not price > 0:
            continue
        if book.has_live_row(symbol, side):
            continue
        idea = SimpleNamespace(
            id="", asset=symbol, direction=SimpleNamespace(value=side),
            entry_price=h["entry"], stop_loss=h["stop_loss"], take_profit=h["tp1"],
            strategy_type="swing")
        tf = str(h.get("tf") or "")
        # A first target past the window's extreme is measured apart
        # (`ShadowBook.tag_report`); the row is written either way.
        tags = (TP1_PAST_EXTREME,) if h.get("tp1_past_extreme") is True else ()
        row = book.record_rejection(
            idea, [f"DEEPSCAN:{tf}"], "deep scan hit",
            ref_price=float(price), now_ts=now_ts,
            scope=DEEPSCAN_SOURCE, source=DEEPSCAN_SOURCE, tags=tags)
        if row is not None:
            written += 1
    return written


def tag_line(book: Optional[ShadowBook] = None) -> str:
    """One line for `/shadow`: the Deep Scan ledger's closed rows, the ones
    whose first target sat past the extreme of the bars it read apart from
    the rest (`ShadowBook.tag_report`), or ``""`` while none has closed.

    R after fees with funding unpriced, and an average over no row is a dash.
    """
    rep = (DEEPSCAN_SHADOW if book is None else book).tag_report()
    tagged, rest = rep.get(TP1_PAST_EXTREME) or {}, rep.get("untagged") or {}
    if not (tagged.get("closed") or rest.get("closed")):
        return ""

    def avg(cell: dict) -> str:
        v = cell.get("avg_r_after_fees")
        return "—" if v is None else f"{v:+.2f}R"

    return (f"<b>Deep Scan ledger</b> (R after fees, funding unpriced): first target "
            f"past the bars it read {tagged.get('closed') or 0} closed, avg {avg(tagged)}; "
            f"the rest {rest.get('closed') or 0} closed, avg {avg(rest)}.")


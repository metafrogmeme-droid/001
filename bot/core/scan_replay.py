"""Replay shadow-book rows on 15m bars under a scan-card fill rule.

READ-ONLY ARITHMETIC. Nothing here places, sizes or influences an order, and
nothing here reads a live book. It answers one question about a ledger that
already exists: had each signal's limit been placed ``offset_atr`` back from
the signal close and left to rest until ``expiry``, which would have filled,
and what would the filled ones have made at the stop and target ON RECORD?

The method is the 19 Dec 2026 replay's, written down so it can be re-run:

* **entry**: the last 15m close at or before the signal, minus (LONG) or plus
  (SHORT) ``offset_atr`` x ATR14 of the closed 4h bars to that moment. A spec
  with no offset uses the entry on the record.
* **stop and target**: the row's own. A replayed entry that is not strictly
  between them is not a trade and is counted as ``invalid``.
* **fill**: a 15m bar that opens before the deadline and trades at the limit.
  A limit already at or through the signal close fills at once, as a taker.
  A spec that carries the resting-fill knobs (`limit_shadow.realistic_fill`)
  fills as `limit_shadow.REALISTIC` does, by asking the function its
  `simulate` asks (`bot/backtest/limit_fill.decide_resting_fill`): a bar that
  opened before the order existed cannot fill it, a bar must trade
  ``through_bp`` through the limit, ``queue_sure_bp`` fills whatever the
  queue, and between the two the seeded draw decides. A bare touch does not.
* **exit**: stop first. In the bar that filled, only the stop is read (its
  high or low may have printed before the fill); the target is read from the
  next bar. Seven days after the signal an open trade closes at the mark.
* **deadline**: ``wall_clock`` is four hours after the signal. ``bar_tied``
  is the close of the first full 4h bar after it (`bot/core/bar_expiry.py`).

THREE THINGS THIS CANNOT TELL YOU, each said in the result and not folded
into a figure. A row with no bars is ``no_bars``, never an unfilled limit. A
trade the bars end on before it resolved is ``open``, never a loss. And a
15m bar is kinder than the ticker stream the live shadow book fills on (it
sees every wick), so the figures compare variants with each other and are
not a forecast of any of them.

R is (exit - entry) / (entry - stop), signed by direction: no size, no fee.
``net_r`` is the same trade after fees and funding
(`trade_costs.net_r_multiple`): maker in for a resting fill, taker in for a
fill at the signal close, `EXIT_LIQUIDITY` out at the target, `STOP_LIQUIDITY`
at the stop, taker at the horizon mark. Funding is priced only from prints
that bracket the trade (`limit_shadow.funding_bp`); without them the trade is
``unpriced`` and its ``net_r`` carries fees alone, said so, never a zero.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any, Mapping, Optional, Sequence

from bot.backtest.limit_fill import decide_resting_fill
from bot.core import trade_costs
from bot.core.bar_expiry import BAR_TIED, bar_tied_expiry_ts
from bot.core.limit_shadow import FillSpec, _Cfg, _Idea, funding_bp
from bot.core.shadow_book import FILL_WINDOW_SEC, TRADE_HORIZON_SEC, gate_category

BAR_15M_SEC = 900
BAR_4H_SEC = 14400
ATR_PERIOD = 14

#: Per-row outcomes. `closed` rows carry an R; the others never do.
CLOSED, UNFILLED, OPEN, NO_BARS, INVALID = (
    "closed", "never_filled", "open", "no_bars", "invalid")

#: The ledger's own statuses (`shadow_book.py`), for `ledger_counts`.
LEDGER_STATUSES = ("pending", "open", "closed", "never_filled")


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def atr_4h(bars: Sequence[Sequence[float]], upto_ts: float) -> Optional[float]:
    """ATR14 of the CLOSED 4h bars built from the 15m ``bars`` that closed at
    or before ``upto_ts`` (seconds). None with fewer than fifteen 4h bars:
    an ATR nobody could compute is not a small one.

    A 4h bar counts only when all sixteen of its 15m bars are present, so a
    gap in the series shortens the history instead of drawing a thin bar.
    """
    groups: dict[int, list[float]] = {}
    counts: dict[int, int] = {}
    for ts, _o, h, low, c in (b[:5] for b in bars):
        if ts + BAR_15M_SEC > upto_ts:
            break
        key = int(ts // BAR_4H_SEC)
        g = groups.get(key)
        if g is None:
            groups[key] = [h, low, c]
            counts[key] = 1
        else:
            g[0] = max(g[0], h)
            g[1] = min(g[1], low)
            g[2] = c
            counts[key] += 1
    full = [groups[k] for k in sorted(groups) if counts[k] == BAR_4H_SEC // BAR_15M_SEC]
    if len(full) < ATR_PERIOD + 1:
        return None
    trs = []
    for prev, cur in zip(full[-ATR_PERIOD - 1:-1], full[-ATR_PERIOD:]):
        trs.append(max(cur[0] - cur[1], abs(cur[0] - prev[2]), abs(cur[1] - prev[2])))
    atr = sum(trs) / len(trs)
    return atr if atr > 0 else None


def deadline_ts(created_ts: float, spec: FillSpec) -> float:
    """When the spec's limit stops resting, in seconds."""
    if spec.expiry == BAR_TIED:
        return float(bar_tied_expiry_ts(created_ts))
    return float(created_ts) + FILL_WINDOW_SEC


def _resting_rule(spec: FillSpec) -> bool:
    """True when ``spec`` carries a knob `decide_resting_fill` reads; a bare
    spec keeps the touch it has always meant."""
    if spec.reclaim:
        # A reclaim enters at a bar's close, a price this replay does not draw.
        raise ValueError(f"{spec.name}: a reclaim spec is not replayed here")
    return spec.through_bp is not None or spec.queue_p is not None


def _exit_liquidity(exit_: str) -> str:
    if exit_ == "tp":
        return trade_costs.EXIT_LIQUIDITY
    if exit_ == "sl":
        return trade_costs.STOP_LIQUIDITY
    return trade_costs.TAKER            # the horizon mark is closed at market


def replay_row(row: Mapping, bars: Optional[Sequence[Sequence[float]]],
               spec: FillSpec, funding_prints: Optional[Sequence[tuple]] = None) -> dict:
    """One row under one spec: ``{"status", "r", "exit", "entry"}``, and for a
    closed trade ``entry_liquidity``, ``net_r``, ``funding`` and ``funding_r``.

    ``bars`` are the symbol's 15m rows ``[ts_seconds, o, h, l, c]`` ascending.
    ``funding_prints`` are the symbol's ``(time_ms, rate)`` pairs, or None
    when none were read.
    """
    resting = _resting_rule(spec)
    out: dict[str, Any] = {"status": NO_BARS, "r": None, "exit": None, "entry": None}
    created = _num(row.get("created_ts"))
    sl, tp = _num(row.get("sl")), _num(row.get("tp"))
    side = row.get("direction")
    if created is None or sl is None or tp is None or side not in ("LONG", "SHORT"):
        out["status"] = INVALID
        return out
    if not bars:
        return out
    # The signal bar: the last 15m bar that had closed when the row was made.
    sig = -1
    for i, b in enumerate(bars):
        if b[0] + BAR_15M_SEC <= created:
            sig = i
        else:
            break
    if sig < 0 or sig + 1 >= len(bars):
        return out
    close = float(bars[sig][4])
    long = side == "LONG"
    if spec.offset_atr is None:
        entry = _num(row.get("entry"))
    else:
        atr = atr_4h(bars, created)
        if atr is None:
            return out
        entry = close - spec.offset_atr * atr if long else close + spec.offset_atr * atr
    if entry is None or entry <= 0:
        out["status"] = INVALID
        return out
    if not (sl < entry < tp if long else tp < entry < sl):
        out.update(status=INVALID, entry=entry)
        return out
    out["entry"] = entry
    risk = abs(entry - sl)
    deadline = deadline_ts(created, spec)
    horizon = created + TRADE_HORIZON_SEC

    def r_at(px: float) -> float:
        return (px - entry) / risk if long else (entry - px) / risk

    def closed(r: float, exit_: str, fill_i: int, exit_ts: float) -> dict:
        # A bar fill is stamped at its bar's open and a bar exit at its bar's
        # close: the widest the bar allows, so no print the trade may have
        # held through is left out of its funding.
        out.update(status=CLOSED, r=r, exit=exit_)
        f_ms = int(1000 * (bars[fill_i][0] if fill_i > sig else created))
        x_ms = int(1000 * exit_ts)
        trade = {"side": side, "fill_ms": f_ms, "exit_ms": x_ms, "exits": [[x_ms, 1.0]]}
        bp = None if funding_prints is None else funding_bp(trade, funding_prints)
        out["funding"] = "unpriced" if bp is None else "priced"
        rho = risk / entry
        out["funding_r"] = None if bp is None else (bp / 10_000.0) / rho
        out["net_r"] = trade_costs.net_r_multiple(
            r, rho, entry_liquidity=out["entry_liquidity"],
            exit_liquidity=_exit_liquidity(exit_),
            funding_frac=0.0 if bp is None else bp / 10_000.0)
        return out

    cfg = _Cfg(spec) if resting else None
    order = {"idea": _Idea(str(row.get("symbol") or ""), side), "px": entry,
             "placed_ts": float(created)}
    filled = (close <= entry) if long else (close >= entry)
    fill_bar = sig if filled else None
    for i in range(sig + 1, len(bars)):
        ts, o, h, low, c = bars[i][:5]
        if fill_bar is None:
            if ts >= deadline:
                out["status"] = UNFILLED
                return out
            if cfg is not None:
                bar = SimpleNamespace(timestamp=float(ts), open=o, high=h, low=low, close=c)
                if decide_resting_fill(cfg, order, bar) != "fill":
                    continue
            elif not ((low <= entry) if long else (h >= entry)):
                continue
            fill_bar = i
        out["entry_liquidity"] = trade_costs.TAKER if fill_bar == sig else trade_costs.MAKER
        if ts >= horizon:
            return closed(r_at(float(bars[i - 1][4])), "horizon", fill_bar, ts)
        if (low <= sl) if long else (h >= sl):
            return closed(-1.0, "sl", fill_bar, ts + BAR_15M_SEC)
        if i > fill_bar and ((h >= tp) if long else (low <= tp)):
            return closed(r_at(tp), "tp", fill_bar, ts + BAR_15M_SEC)
    # The bars ran out. A limit still resting had no bar say it expired; a
    # filled trade had none say it resolved. Neither is a result.
    out["status"] = OPEN if fill_bar is not None else NO_BARS
    return out


def _gate_names(row: Mapping) -> list[str]:
    """The categories of every gate the row names, once each, read as the
    ledger's own scoreboard reads them (`shadow_book.gate_category`)."""
    return list(dict.fromkeys(gate_category(g) for g in (row.get("gates") or ())))


def replay(rows: Sequence[Mapping], bars: Mapping[str, Sequence[Sequence[float]]],
           spec: FillSpec, funding: Optional[Mapping[str, Sequence[tuple]]] = None) -> dict:
    """Every row under one spec, and the figures the comparison reads.

    ``fill_rate`` is filled over the signals that HAD bars and a valid entry;
    ``win_rate``, ``avg_r`` and ``total_r`` are over closed trades. Each is
    None when its denominator is zero: no closed trade is not a 0% win rate.
    ``avg_net_r`` is the closed trades' mean after fees, and after funding
    when ``funding`` is "priced", which it is only when every closed trade's
    funding was read from prints (``funding`` maps a symbol to its prints).
    ``by_gate`` is the fill rate per gate category, counting a row under
    every gate it names, as `ledger_counts` does.
    """
    tally = {CLOSED: 0, UNFILLED: 0, OPEN: 0, NO_BARS: 0, INVALID: 0}
    rs: list[float] = []
    nets: list[float] = []
    priced = 0
    wins = 0
    exits = {"tp": 0, "sl": 0, "horizon": 0}
    by_gate: dict[str, dict] = {}
    for row in rows:
        sym = str(row.get("symbol"))
        got = replay_row(row, bars.get(sym), spec,
                         funding_prints=None if funding is None else funding.get(sym))
        tally[got["status"]] += 1
        for g in _gate_names(row):
            cell = by_gate.setdefault(g, {"with_bars": 0, "filled": 0})
            if got["status"] in (CLOSED, UNFILLED, OPEN):
                cell["with_bars"] += 1
                cell["filled"] += got["status"] != UNFILLED
        if got["status"] == CLOSED:
            rs.append(float(got["r"]))
            exits[got["exit"]] += 1
            if got["r"] > 0:
                wins += 1
            if got["net_r"] is not None:
                nets.append(float(got["net_r"]))
            priced += got["funding"] == "priced"
    with_bars = tally[CLOSED] + tally[UNFILLED] + tally[OPEN]
    filled = tally[CLOSED] + tally[OPEN]
    for cell in by_gate.values():
        cell["fill_rate"] = (cell["filled"] / cell["with_bars"]) if cell["with_bars"] else None
    return {
        "spec": spec.name, "expiry": spec.expiry, "offset_atr": spec.offset_atr,
        "fill_model": "resting" if _resting_rule(spec) else "touch",
        "signals": len(rows), "with_bars": with_bars,
        "no_bars": tally[NO_BARS], "invalid": tally[INVALID],
        "filled": filled, "unfilled": tally[UNFILLED], "open": tally[OPEN],
        "closed": tally[CLOSED], "wins": wins, "exits": exits,
        "fill_rate": (filled / with_bars) if with_bars else None,
        "win_rate": (wins / len(rs)) if rs else None,
        "avg_r": (sum(rs) / len(rs)) if rs else None,
        "total_r": sum(rs) if rs else None,
        "avg_net_r": (sum(nets) / len(nets)) if nets and len(nets) == len(rs) else None,
        "funding": "priced" if rs and priced == len(rs) else "unpriced",
        "by_gate": dict(sorted(by_gate.items())),
    }


def ledger_counts(rows: Sequence[Mapping]) -> dict:
    """The ledger's own status counts, and the per-gate closed figures.

    A row whose status is not one the ledger writes is counted as
    ``unreadable``. Per gate, ``n`` and ``mean_r`` are over CLOSED rows that
    carry a readable R and name the gate ANYWHERE in their ``gates`` list, so
    a row several gates refused is in each of their figures and the per-gate
    counts sum to more than the closed total. (`ShadowBook.gate_report`
    charges each row to one gate; this is the wider reading the 19 Dec 2026
    figures were quoted in.)
    """
    counts = {s: 0 for s in LEDGER_STATUSES}
    counts["unreadable"] = 0
    tp = sl = 0
    closed_r: list[float] = []
    gates: dict[str, list[float]] = {}
    for row in rows:
        status = row.get("status")
        if status not in counts or status == "unreadable":
            counts["unreadable"] += 1
            continue
        counts[status] += 1
        if status != "closed":
            continue
        outcome = row.get("outcome")
        tp += outcome == "tp"
        sl += outcome == "sl"
        r = _num(row.get("r"))
        if r is None:
            continue
        closed_r.append(r)
        for g in dict.fromkeys(str(g).split(":")[0] for g in (row.get("gates") or ())):
            gates.setdefault(g, []).append(r)
    return {
        "rows": len(rows), **counts, "tp": tp, "sl": sl,
        "win_rate": (sum(1 for r in closed_r if r > 0) / len(closed_r)) if closed_r else None,
        "total_r": sum(closed_r) if closed_r else None,
        "gates": {g: {"n": len(v), "mean_r": sum(v) / len(v)} for g, v in sorted(gates.items())},
    }

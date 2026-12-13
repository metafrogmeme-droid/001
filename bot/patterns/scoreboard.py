"""The paper scoreboard and a card's hit-rate tile, from results.json only.

Every figure here is computed from the forward paper trades the store holds,
and none is written into this file: ``tests/test_pattern_scoreboard.py``
fails the build on a numeric literal other than 0, 1, 2, 100 and the one
threshold below.

* A hit is TP1 or better (``tp1``, ``tp2``, ``tp3``). ``stop`` and
  ``time_stop`` are filled trades that did not reach TP1.
* ``expired`` never filled. It is not a trade and not a loss: it is counted
  beside the board, never inside a hit rate or a mean.
* A group (all, one pattern, one direction) with fewer than
  :data:`MIN_TRADES` filled trades shows its counts and "too few trades to
  judge", never a percentage or a mean.
* Until the feed's gate says ``passed`` the board is labelled "Paper results
  · not yet validated", and a card's tile says "Hit rate: pending paper
  replay" with no percentage and no n.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

from bot.patterns.families import FAMILIES, family_label

#: Filled trades a group needs before a percentage or a mean is printed.
MIN_TRADES = 30

HIT_OUTCOMES = ("tp1", "tp2", "tp3")
FILLED_OUTCOMES = HIT_OUTCOMES + ("stop", "time_stop")
EXPIRED = "expired"

EMPTY_TEXT = "no results yet"
TOO_FEW = "too few trades to judge"
NOT_VALIDATED = "Paper results · not yet validated"
PENDING_TILE = "Hit rate: pending paper replay"


def _group(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    filled = [r for r in rows if r["outcome"] in FILLED_OUTCOMES]
    n = len(filled)
    hits = sum(1 for r in filled if r["outcome"] in HIT_OUTCOMES)
    judged = n >= MIN_TRADES
    out: Dict[str, Any] = {"n": n, "hits": hits, "judged": judged,
                           "hit_pct": None, "mean_net_r": None}
    if judged:
        out["hit_pct"] = round(100 * hits / n)
        out["mean_net_r"] = round(sum(float(r["net_r"]) for r in filled) / n, 2)
    return out


def summarize(trades: Iterable[Dict[str, Any]], *, gate_status: Optional[str]) -> Dict[str, Any]:
    """The board for ``trades`` (already validated by ``feed``)."""
    rows = list(trades)
    validated = gate_status == "passed"
    board: Dict[str, Any] = {
        "state": "empty" if not rows else "ok",
        "validated": validated,
        "label": None if validated else NOT_VALIDATED,
        "min_trades": MIN_TRADES,
        "overall": None, "by_pattern": {}, "by_direction": {},
        "expired": sum(1 for r in rows if r["outcome"] == EXPIRED),
    }
    if not rows:
        return board
    board["overall"] = _group(rows)
    for key in FAMILIES:
        mine = [r for r in rows if r["pattern"] == key]
        if mine:
            board["by_pattern"][key] = _group(mine)
    for direction in ("long", "short"):
        mine = [r for r in rows if r["direction"] == direction]
        if mine:
            board["by_direction"][direction] = _group(mine)
    return board


def _fmt_r(x: float) -> str:
    return ("+" if x >= 0 else "−") + f"{abs(x):.2f}R"


def group_text(g: Dict[str, Any]) -> str:
    """One group in words, its n always beside its figures."""
    if not g["judged"]:
        return f"n={g['n']} · {g['hits']} reached TP1 or better · {TOO_FEW}"
    return (f"{g['hit_pct']}% reached TP1 or better · mean {_fmt_r(g['mean_net_r'])} "
            f"· n={g['n']}")


def summary_line(board: Dict[str, Any]) -> str:
    """The one line under the Telegram cards."""
    if board["state"] == "empty":
        return f"Paper scoreboard: {EMPTY_TEXT}"
    parts = [f"Paper scoreboard: {group_text(board['overall'])}"]
    if board["expired"]:
        parts.append(f"{board['expired']} expired without a fill")
    if board["label"]:
        parts.append(board["label"])
    return " · ".join(parts)


def board_rows(board: Dict[str, Any]) -> List[Dict[str, str]]:
    """Rows for a table: all trades, then each pattern, then each direction."""
    if board["state"] == "empty":
        return []
    out = [{"group": "All patterns", **_cells(board["overall"])}]
    for key, g in board["by_pattern"].items():
        out.append({"group": family_label(key), **_cells(g)})
    for direction, g in board["by_direction"].items():
        out.append({"group": direction.upper(), **_cells(g)})
    return out


def _cells(g: Dict[str, Any]) -> Dict[str, str]:
    n = f"n={g['n']}"
    if not g["judged"]:
        return {"n": n, "hits": f"{g['hits']} of {g['n']} reached TP1", "hit_rate": TOO_FEW, "mean": ""}
    return {"n": n, "hits": f"{g['hits']} of {g['n']} reached TP1",
            "hit_rate": f"{g['hit_pct']}%", "mean": _fmt_r(g["mean_net_r"])}


def hit_rate_tile(pattern: str, trades: Iterable[Dict[str, Any]], *,
                  gate_status: Optional[str], results_state: str) -> Dict[str, Any]:
    """The card's tile for ``pattern`` (a family key).

    ``state`` is one of pending | failed | absent | unavailable | too_few |
    measured, and ``text`` is the sentence the card prints. A percentage
    appears only when the gate passed and the pattern has
    :data:`MIN_TRADES` filled forward paper trades."""
    tile: Dict[str, Any] = {"state": "pending", "text": PENDING_TILE, "pct": None, "n": None}
    if gate_status == "failed":
        tile.update(state="failed", text="Hit rate: paper replay did not pass")
        return tile
    if gate_status != "passed":
        return tile
    if results_state == "absent":
        tile.update(state="absent", text=f"Hit rate: {EMPTY_TEXT}")
        return tile
    if results_state != "ok":
        tile.update(state="unavailable", text="Hit rate: paper results unavailable")
        return tile
    g = _group([r for r in trades if r["pattern"] == pattern])
    if not g["judged"]:
        tile.update(state="too_few", n=g["n"],
                    text=f"Hit rate: {TOO_FEW} · n={g['n']} paper trades")
        return tile
    tile.update(state="measured", pct=g["hit_pct"], n=g["n"],
                text=f"{g['hit_pct']}% · n={g['n']} paper trades")
    return tile

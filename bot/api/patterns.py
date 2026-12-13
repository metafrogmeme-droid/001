"""The pattern feed for the website: two read-only routes on the bridge.

    GET /chartpatterns/feed        the open signals as card models, newest first
    GET /chartpatterns/scoreboard  the paper scoreboard, from results.json only

Not ``/patterns/...``: ``GET /patterns/{symbol}`` on ``api_bridge.py`` is
Deep Scan's live chart read for one symbol, and ``/patterns/feed`` would be
that route's symbol ``FEED`` the day the registration order changed.

Both read ``${RUNECLAW_STATE_DIR:-data}/patterns/`` through
``bot.patterns.feed`` (which validates it) and write nothing; there is no
other method. The website reaches them through ``app/routes/chart_patterns.js``,
which applies ``PATTERN_SIGNALS_ENABLED`` (the website's own copy of the
flag) and the admin preview: the bridge is internal and decides neither.

A card model carries R multiples and words, never a coin price, and the
scoreboard carries counts, percentages and R, never a dollar figure. A
feed that cannot be shown is a state with a sentence (``absent``, ``stale``,
``invalid``), never an empty list that would read as "nothing happened".
An error names the exception class only.

PAPER ONLY: nothing here imports the order path
(``tests/test_pattern_signals_never_reach_the_order_path.py``).
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from bot.patterns import scoreboard, view
from bot.patterns.families import FAMILIES, family_label
from bot.patterns.feed import ABSENT, INVALID, OK, STALE, read_store

patterns_router = APIRouter()

#: Cards the feed route serves at most; the feed itself holds at most 200.
MAX_CARDS = 50

_MESSAGES = {
    ABSENT: "no signals yet",
    STALE: "feed stale: the newest file is more than nine hours old, so no cards are shown",
}


def _unavailable(exc: Exception, extra: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=503,
                        content={"state": "unavailable", "error": type(exc).__name__, **extra})


@patterns_router.get("/chartpatterns/feed")
async def patterns_feed() -> Any:
    try:
        store = read_store()
    except Exception as exc:  # noqa: BLE001 - the class, never the message
        return _unavailable(exc, {"cards": []})
    reading = store.feed
    out: Dict[str, Any] = {
        "state": reading.state,
        "reason": reading.reason,
        "message": None,
        "gate_status": reading.gate_status,
        "generated_at": reading.generated_at,
        "candle_close_ts": reading.candle_close_ts,
        "cards": [],
        "filters": {"patterns": [], "symbols": [], "directions": ["long", "short"]},
        "trade_refusal": view.TRADE_REFUSAL,
    }
    if reading.state != OK:
        out["message"] = (_MESSAGES.get(reading.state)
                          or f"feed unreadable: refused by rule {reading.reason}")
        return out
    rows = sorted((s for s in reading.signals if s["status"] == "open"),
                  key=lambda s: s["decision_close_ts"], reverse=True)[:MAX_CARDS]
    cards: List[Dict[str, Any]] = [
        view.card_view(s, gate_status=reading.gate_status, trades=store.results.trades,
                       results_state=store.results.state) for s in rows]
    out["cards"] = cards
    if not cards:
        out["message"] = "no open signals right now"
    keys = [k for k in FAMILIES if any(c["pattern"] == k for c in cards)]
    out["filters"]["patterns"] = [{"key": k, "label": family_label(k)} for k in keys]
    out["filters"]["symbols"] = sorted({c["pair"] for c in cards})
    return out


@patterns_router.get("/chartpatterns/scoreboard")
async def patterns_scoreboard() -> Any:
    try:
        store = read_store()
    except Exception as exc:  # noqa: BLE001 - the class, never the message
        return _unavailable(exc, {"rows": []})
    res = store.results
    gate = store.feed.gate_status if store.feed.state in (OK, STALE) else None
    out: Dict[str, Any] = {
        "state": res.state,
        "reason": res.reason,
        "message": None,
        "validated": gate == "passed",
        "label": None if gate == "passed" else scoreboard.NOT_VALIDATED,
        "min_trades": scoreboard.MIN_TRADES,
        "too_few_text": scoreboard.TOO_FEW,
        "rows": [],
        "expired": None,
        "summary": None,
    }
    if res.state == ABSENT:
        out["message"] = scoreboard.EMPTY_TEXT
        return out
    if res.state == INVALID:
        out["message"] = f"paper results unreadable: refused by rule {res.reason}"
        return out
    board = scoreboard.summarize(res.trades, gate_status=gate)
    out["rows"] = scoreboard.board_rows(board)
    out["expired"] = board["expired"]
    out["summary"] = scoreboard.summary_line(board)
    if board["state"] == "empty":
        out["message"] = scoreboard.EMPTY_TEXT
    return out


__all__ = ["patterns_router"]

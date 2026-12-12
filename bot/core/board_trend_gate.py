"""An optional gate on the signal board: no LONG call while its 4h trend is down.

OFF unless ``BOARD_LONG_TREND_GATE_ENABLED`` is a true word (true, 1, yes).
While it is off nothing here reads a candle, and ``publish_signals`` records
and sends exactly the rows it was handed.

WHAT IT GATES. The board: the published-signal stream, which
``signal_outcomes.publish_signals`` records in the outcome ledger and sends to
the website. A LONG row whose market's 4h trend is down is neither recorded
nor sent. Nothing else changes: the engine's pending idea, its private alert,
its buttons and every order path are untouched, and a SHORT row is never
gated.

THE TREND is the v2.1 recipe's, read the way the limit scanner's filter reads
it (``strategy_scan.read_trends``): EMA20 against EMA50 on closed 4h bars.
"Down" is ``recipe.SHORT``, the fast average below the slow one, and nothing
else.

READ FIRST, ASKED AT THE PUBLISH. ``publish_signals`` is synchronous and runs
on the event loop, so it cannot fetch a candle. Every async caller of a
producer's publish step awaits ``prepare`` first, which reads the 4h trend of
the markets its LONG rows name; ``judge`` answers from that reading. The trend
reads closed 4h bars only, so it is fixed for the whole 4h bar: a definite
side is kept until the bar ends and not read again. A market that named no
side or could not be read is read again on the next ``prepare``, and no
reading from an earlier bar is used.

UNREAD IS NOT DOWN. A LONG row whose trend was not read for this bar (the
fetch failed, the series named no side, or nothing read it) is published,
and the log says how many and why. The gate withholds a call on a reading,
never on its absence: the rule ``publish_signals`` already follows when the
ledger cannot say whether a row re-offers a call.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Iterable, NamedTuple, Optional

from bot.core.signal_outcomes import call_market
from bot.core.v21 import recipe

logger = logging.getLogger(__name__)

#: The switch. Off unless set to a true word.
FLAG = "BOARD_LONG_TREND_GATE_ENABLED"
#: How long ``prepare`` waits for the venue. A market not read by then is
#: unread, and its LONG rows are published.
READ_TIMEOUT_S = 10.0
#: Why a LONG row is held off the board.
DOWN_WHY = "its 4h trend is down (EMA20 below EMA50 on closed 4h bars)"

#: ``{market: (4h bar index, side or None, why it was not read or "")}``,
#: the readings ``prepare`` took for the current 4h bar.
_READ: dict[str, tuple[int, Optional[str], str]] = {}


def gate_on() -> bool:
    """True when ``BOARD_LONG_TREND_GATE_ENABLED`` is a true word. Read at
    each call, never cached, so turning it off needs no restart."""
    from bot.config import _env_bool
    return _env_bool(FLAG, False)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _bar(now_ms: int) -> int:
    return now_ms // recipe.FOUR_HOUR_MS


def _row_of(item: Any) -> dict:
    """A published row, or the engine's idea it will be published from (the
    idea's ``asset`` is the row's ``symbol``)."""
    if isinstance(item, dict):
        return item
    return {"symbol": getattr(item, "asset", None), "direction": getattr(item, "direction", None)}


def _long_markets(items: Iterable[Any]) -> list[str]:
    """The markets the LONG items name, each once, in order."""
    out: list[str] = []
    for item in items or ():
        cm = call_market(_row_of(item))
        if cm is not None and cm[1] == "LONG" and cm[0] not in out:
            out.append(cm[0])
    return out


async def prepare(engine: Any, items: Iterable[Any], now_ms: Optional[int] = None) -> None:
    """Read the 4h trend of each market a LONG item names, for this 4h bar.

    ``items`` are the rows about to be published, or the engine's ideas they
    are built from. Nothing when the gate is off. Never raises: a failure is
    logged by its exception class and leaves the markets unread, so their
    LONG rows are published.
    """
    if not gate_on():
        return
    try:
        now = _now_ms() if now_ms is None else now_ms
        bar = _bar(now)
        for market in [m for m, got in _READ.items() if got[0] != bar]:
            del _READ[market]
        want = [m for m in _long_markets(items)
                if not (m in _READ and _READ[m][1] is not None)]
        if not want:
            return
        from bot.core import strategy_scan
        exchange = await engine.scanner._get_futures_exchange()
        sides, unread = await strategy_scan.read_trends(exchange, want, now,
                                                        timeout_s=READ_TIMEOUT_S)
        for market in want:
            if market in unread:
                _READ[market] = (bar, None, unread[market])
            elif market in sides:
                _READ[market] = (bar, sides[market], "")
    except Exception as exc:  # noqa: BLE001 -- named, never its message
        logger.warning("board trend gate: the 4h trend was not read (%s); LONG calls "
                       "without a reading are published", type(exc).__name__)


class Verdict(NamedTuple):
    """What the gate makes of a batch: each list holds ``(key, market, why)``."""

    #: The rows to publish, in the order they came.
    kept: list
    #: LONG rows held off the board: their market's 4h trend is down.
    held: list
    #: LONG rows published with no reading of their 4h trend for this bar.
    unread: list


def judge(rows: list[dict], now_ms: int) -> Verdict:
    """The gate's answer for ``rows`` at ``now_ms``, from this bar's readings.

    Asked whether the gate is on or not; ``apply`` is what asks only when it
    is on.
    """
    bar = _bar(now_ms)
    kept: list[dict] = []
    held: list[tuple[str, str, str]] = []
    unread: list[tuple[str, str, str]] = []
    for row in rows:
        cm = call_market(row)
        if cm is None or cm[1] != "LONG":
            kept.append(row)
            continue
        market = cm[0]
        key = str(row.get("signal_key") or "")
        got = _READ.get(market)
        if got is None or got[0] != bar:
            unread.append((key, market, "its 4h trend was not read for this 4h bar"))
        elif got[2]:
            unread.append((key, market, f"its 4h trend could not be read ({got[2]})"))
        elif got[1] is None:
            unread.append((key, market, "its 4h trend names no side"))
        elif got[1] == recipe.SHORT:
            held.append((key, market, DOWN_WHY))
            continue
        kept.append(row)
    return Verdict(kept, held, unread)


def apply(rows: list[dict]) -> list[dict]:
    """The rows the board publishes: all of them when the gate is off, and
    otherwise all but the LONG rows whose market's 4h trend is down. Says
    what it held, and what it published unread."""
    if not gate_on():
        return rows
    verdict = judge(rows, _now_ms())
    if verdict.held:
        logger.info("board trend gate: %d LONG call(s) held off the board, %s: %s",
                    len(verdict.held), DOWN_WHY,
                    ", ".join(f"{m} ({k})" for k, m, _why in verdict.held))
    if verdict.unread:
        logger.warning("board trend gate: %d LONG call(s) published with no 4h trend "
                       "reading: %s", len(verdict.unread),
                       "; ".join(f"{m} ({k}): {why}" for k, m, why in verdict.unread))
    return verdict.kept

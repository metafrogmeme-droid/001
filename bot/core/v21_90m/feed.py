"""The 90m feed: public candles in, one snapshot per closed 15m candle out.

It asks the exchange for candles and for nothing else: no balance, no
position, no order. The client it is handed is the bot's keyless futures
client, and the read is the 4h feed's (``bot.core.v21.feed.read_series``):
the newest closed candles of a series, and after the first read only the ones
it does not hold.

Per pair it holds 416 closed 15m candles (the 400 a reading looks at, and the
16 closes before them that the replay walks) and the 120 closed 4h candles
of the trend. One pair that cannot be read is named unread, with the class of
what went wrong, and the others are still read: one dead source must not
blank the board.

The shadow record (``stats.read_record``) is read with each reading and
travels in the snapshot, so the website shows the record the bot read.

Started only while ``V21_90M_VIEW_ENABLED`` is on (``alerts_monitor``). While
it is off an admin's ``/v21 90m`` asks :func:`refresh_feed90` itself, which
reads at most once per 15m close and pushes nothing.

A feed that has stopped reading says so (:func:`feed90_fault`).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bot.core.v21.bars import Candle, last_closed_check
from bot.core.v21.feed import (
    CONCURRENCY,
    FIRST_READING_GRACE_MS,
    RETRY_DELAYS_MS,
    SYMBOL_TIMEOUT_S,
    next_read_at_ms,
    read_series,
    wall_clock_ms,
)

from . import recipe
from .snapshot import (
    FRESH_FOR_MS,
    REASON_READ_FAILED,
    STATE_READ,
    assemble_snapshot,
    missing_row,
    snapshot_row,
)
from .stats import read_record

logger = logging.getLogger(__name__)

#: 15m candles asked for: the window, the replay, and the one still forming.
QUARTER_LIMIT = recipe.WINDOW_QUARTERS + recipe.REPLAY_CHECKS + 1
#: 4h candles asked for: the trend's bars and the one still forming.
TREND_LIMIT = recipe.TREND_BARS + 1


@dataclass
class Feed90State:
    """What the feed holds between readings.

    ``rows`` and ``charts`` belong to the 15m close ``close_ms``.
    ``started_ms`` is when the loop began, ``None`` for a state no loop runs
    on, and ``read_close_ms`` the newest close of which at least one pair was
    read.
    """

    snapshot: dict | None = None
    close_ms: int | None = None
    started_ms: int | None = None
    read_close_ms: int | None = None
    rows: dict[str, dict] = field(default_factory=dict)
    charts: dict[str, dict] = field(default_factory=dict)
    reads: int = 0
    series: dict[tuple[str, str], tuple[Candle, ...]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def held_feed90(holder: Any) -> Feed90State | None:
    """The 90m feed state ``holder`` already has; ``None`` when it has none. Makes nothing."""
    state = getattr(holder, "_v21_90m_feed", None)
    return state if isinstance(state, Feed90State) else None


def feed90_state(holder: Any) -> Feed90State:
    """The one 90m feed state of ``holder`` (the engine), made on first use."""
    state = held_feed90(holder)
    if state is None:
        state = Feed90State()
        holder._v21_90m_feed = state
    return state


async def _read_pair(
    exchange: Any,
    symbol: str,
    now_ms: int,
    series: dict[tuple[str, str], tuple[Candle, ...]],
) -> tuple[dict, dict | None]:
    """Read ``symbol``'s two series into ``series`` and return its row and chart."""
    got: list[tuple[Candle, ...]] = []
    for timeframe, limit in ((recipe.QUARTER_TIMEFRAME, QUARTER_LIMIT),
                             (recipe.TREND_TIMEFRAME, TREND_LIMIT)):
        key = (symbol, timeframe)
        series[key] = await read_series(exchange, symbol, timeframe, limit, now_ms,
                                        series.get(key, ()))
        got.append(series[key])
    quarters, trend = got
    # The replay reads seventeen closes of Decimal arithmetic: off the event loop.
    return await asyncio.to_thread(
        snapshot_row, symbol, quarters=quarters, trend_candles=trend, now_ms=now_ms)


async def refresh_feed90(
    state: Feed90State,
    get_exchange: Callable[[], Awaitable[Any]],
    *,
    now_ms: int | None = None,
    stats_path: Path | None = None,
) -> dict:
    """Make the reading for the current 15m close and return its snapshot.

    Pairs already read for this close are not asked again; when every one
    was, the held snapshot is returned as it is. Two callers at once share
    one reading. Never raises for a pair that could not be read.
    """
    async with state.lock:
        now = wall_clock_ms() if now_ms is None else now_ms
        close_ms = last_closed_check(now) + recipe.CHECK_MS
        if state.close_ms != close_ms:
            state.close_ms, state.rows, state.charts, state.reads = close_ms, {}, {}, 0
        wanted = [s for s in recipe.SYMBOLS if state.rows.get(s, {}).get("state") != STATE_READ]
        if not wanted and state.snapshot is not None:
            return state.snapshot

        try:
            exchange = await get_exchange()
        except Exception as exc:  # noqa: BLE001 - no client is every pair unread
            fault = type(exc).__name__
            for symbol in wanted:
                state.rows[symbol] = missing_row(symbol, REASON_READ_FAILED, fault)
        else:
            gate = asyncio.Semaphore(CONCURRENCY)

            async def one(symbol: str) -> tuple[dict, dict | None]:
                async with gate:
                    try:
                        return await asyncio.wait_for(
                            _read_pair(exchange, symbol, now, state.series), SYMBOL_TIMEOUT_S)
                    except Exception as exc:  # noqa: BLE001 - omit this one, keep the rest
                        return missing_row(symbol, REASON_READ_FAILED, type(exc).__name__), None

            for row, chart in await asyncio.gather(*(one(symbol) for symbol in wanted)):
                state.rows[row["symbol"]] = row
                if chart is None:
                    state.charts.pop(row["symbol"], None)
                else:
                    state.charts[row["symbol"]] = chart
        state.reads += 1

        record = await asyncio.to_thread(read_record, now, stats_path)
        rows = [dict(state.rows[symbol]) for symbol in recipe.SYMBOLS if symbol in state.rows]
        state.snapshot = assemble_snapshot(rows, dict(state.charts), now, record)
        counts = state.snapshot["counts"]
        if counts["read"] > 0:
            state.read_close_ms = close_ms
        logger.info("v2.1 90m reading %d of close %d: %d read, %d unread, record %s",
                    state.reads, close_ms, counts["read"], counts["unread"], record["status"])
        return state.snapshot


def feed90_fault(state: Feed90State, now_ms: int) -> str | None:
    """Why the feed cannot vouch for its board at ``now_ms``; ``None`` when it can.

    The loop runs and no pair has been read for a whole 15m close, or since
    it started. A state no loop runs on has no fault: nothing claimed to read.
    """
    if state.started_ms is None:
        return None
    if state.read_close_ms is None:
        if now_ms - state.started_ms > FIRST_READING_GRACE_MS:
            return "the 90m feed has read no market since it started"
        return None
    if now_ms > state.read_close_ms + FRESH_FOR_MS:
        return "the 90m feed has not read a market for more than one 15m close"
    return None


async def run_feed90(
    state: Feed90State,
    get_exchange: Callable[[], Awaitable[Any]],
    *,
    on_reading: Callable[[dict], Awaitable[None]] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    stats_path: Path | None = None,
) -> None:
    """Read now, then after every 15m close, until cancelled.

    ``on_reading`` is awaited with each new snapshot. Neither a pass nor the
    callback ends the loop by raising; the class is logged, never the message.
    """
    announced: dict | None = None
    if state.started_ms is None:
        state.started_ms = wall_clock_ms()
    while True:
        failed = False
        try:
            snapshot = await refresh_feed90(state, get_exchange, stats_path=stats_path)
        except Exception as exc:  # noqa: BLE001 - the loop outlives one bad pass
            failed = True
            logger.warning("v2.1 90m feed pass failed: %s", type(exc).__name__)
        else:
            if on_reading is not None and snapshot is not announced:
                announced = snapshot
                try:
                    await on_reading(snapshot)
                except Exception as exc:  # noqa: BLE001 - a reader's fault is not the feed's
                    logger.warning("v2.1 90m reading could not be handed on: %s",
                                   type(exc).__name__)
        now = wall_clock_ms()
        if failed or state.close_ms is None or state.snapshot is None:
            wake = now + RETRY_DELAYS_MS[0]
        else:
            wake = next_read_at_ms(now, state.close_ms, state.reads,
                                   state.snapshot["counts"]["unread"])
        await sleep(max(1.0, (wake - now) / 1000))

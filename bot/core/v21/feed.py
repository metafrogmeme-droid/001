"""The v2.1 feed: public candles in, one snapshot per closed 15m candle out.

It asks the exchange for candles and for nothing else: no balance, no
position, no order. The client it is handed is the bot's keyless futures
client, and the read is ``fetch_closed_ohlcv``, the one the backtests use.

Per symbol it holds the three series the live engine asks for (the newest 100
15m candles, the 1h history behind the signal bars, the newest 300 4h candles)
and keeps only closed candles, the newest of each request being the one still
forming. After the first read it asks for the candles it does not hold; an
answer that does not reach what is held is thrown away and the series is read
from scratch, because a series with a hole reads as if those candles never
happened.

One symbol that cannot be read is named unread, with the class of what went
wrong, and the others are still read: the snapshot is a composite view, and
one dead source must not blank the rest. Symbols left unread are read again a
few times inside the same 15m close.

A market younger than the history asked for is unread too, whichever way it
falls short. With some candles it has too few bars to warm the signal up.
With none in the first page of the window it answers with nothing at all: the
shared candle read walks forward from the start of the window and stops at
the first empty page. Either way the row is ``insufficient_history``, never a
side.

The flips of each reading are put on the record (``flips.record_reading``) and
held here until somebody announces them. When the record cannot be read the
board is still published; ``flip_error`` says the flips are not.

A feed that has stopped reading says so (:func:`feed_fault`): no flip is a
fact about the market only while something is reading it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bot.backtest.data_loader import fetch_closed_ohlcv
from bot.utils.json_store import StoreUnreadable
from bot.utils.market_symbols import perp_symbol

from . import recipe
from .bars import Candle, candles_from_rows, last_closed_check
from .flips import record_reading
from .snapshot import (
    FRESH_FOR_MS,
    REASON_READ_FAILED,
    STATE_READ,
    build_snapshot,
    read_row,
    unread_row,
)

logger = logging.getLogger(__name__)

#: How long after a 15m close the feed reads it: the venue needs a moment to
#: print the candle.
READ_DELAY_MS = 20_000
#: When symbols stayed unread, the waits before reading them again inside the
#: same close. After the last one the feed waits for the next close.
RETRY_DELAYS_MS = (40_000, 90_000, 180_000)
#: Symbols read at once.
CONCURRENCY = 6
#: One symbol's three series, start to finish.
SYMBOL_TIMEOUT_S = 30.0
#: A catch-up request asks for the missing candles plus this many: the one
#: still forming, and the newest one already held, so the answer overlaps.
TAIL_MARGIN = 2
#: The most one request for futures candles returns.
MAX_TAIL = 200
#: Flips held for an announcer that never came.
MAX_PENDING_FLIPS = 200
#: How long a feed that has just started may take over its first reading.
FIRST_READING_GRACE_MS = 5 * recipe.MINUTE_MS
#: The longest a record hook may hold the reading (it runs inside the lock).
RECORD_HOOK_TIMEOUT_S = 20.0

#: ``on_record(close_ms, rows, flips)``: see :func:`refresh_feed`.
OnRecord = Callable[[int, list[dict], list[dict]], Awaitable[None]]

_TIMEFRAME_MS = {
    recipe.QUARTER_TIMEFRAME: recipe.CHECK_MS,
    recipe.HISTORY_TIMEFRAME: recipe.HOUR_MS,
    recipe.TREND_TIMEFRAME: recipe.FOUR_HOUR_MS,
}


@dataclass
class FeedState:
    """What the feed holds between readings.

    ``rows`` and ``reads`` belong to the 15m close ``close_ms``. ``flips`` are
    on the record and not announced yet. ``flip_error`` is the class of what
    stopped the last reading from being recorded, ``None`` when it was.
    ``started_ms`` is when the loop began, ``None`` for a state no loop runs
    on, and ``read_close_ms`` the newest 15m close of which at least one
    symbol was read.
    """

    snapshot: dict | None = None
    close_ms: int | None = None
    started_ms: int | None = None
    read_close_ms: int | None = None
    rows: dict[str, dict] = field(default_factory=dict)
    reads: int = 0
    series: dict[tuple[str, str], tuple[Candle, ...]] = field(default_factory=dict)
    flips: list[dict] = field(default_factory=list)
    flip_error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def held_feed(holder: Any) -> FeedState | None:
    """The feed state ``holder`` already has, ``None`` when it has none.

    Makes nothing: a reader that asks an engine no feed was started on gets
    "no feed", and leaves no state behind for the next reader to trust.
    """
    state = getattr(holder, "_v21_feed", None)
    return state if isinstance(state, FeedState) else None


def feed_state(holder: Any) -> FeedState:
    """The one feed state of ``holder`` (the engine), made on first use."""
    state = held_feed(holder)
    if state is None:
        state = FeedState()
        holder._v21_feed = state
    return state


def held_snapshot(holder: Any) -> dict | None:
    """The newest snapshot the feed of ``holder`` made; ``None`` when there is none."""
    state = held_feed(holder)
    return None if state is None else state.snapshot


def feed_started(holder: Any) -> bool:
    """Whether a feed loop was started on ``holder`` in this process.

    "No reading yet" and "nothing here is reading" are different answers to
    the same empty board. This tells them apart.
    """
    state = held_feed(holder)
    return state is not None and state.started_ms is not None


def wall_clock_ms() -> int:
    return int(time.time() * 1000)


async def read_series(
    exchange: Any,
    symbol: str,
    timeframe: str,
    limit: int,
    now_ms: int,
    held: tuple[Candle, ...],
) -> tuple[Candle, ...]:
    """The closed candles of the newest ``limit`` of one series at ``now_ms``.

    ``held`` is what an earlier read kept. When it already ends with the
    newest closed candle nothing is asked. Otherwise the missing candles are
    asked for and merged; if the answer does not reach ``held``, or too many
    are missing for one request, the whole series is read again.
    """
    step = _TIMEFRAME_MS[timeframe]
    newest = now_ms // step * step - step
    if held and held[-1].ts == newest:
        return held
    market = perp_symbol(symbol)
    keep = limit - 1

    async def closed(count: int) -> list[Candle]:
        rows = await fetch_closed_ohlcv(exchange, market, timeframe, count)
        return candles_from_rows([row for row in rows if int(row[0]) + step <= now_ms])

    if held and held[-1].ts < newest:
        asked = (newest - held[-1].ts) // step + TAIL_MARGIN
        if asked <= MAX_TAIL:
            tail = await closed(asked)
            if tail and tail[0].ts <= held[-1].ts + step:
                merged = [c for c in held if c.ts < tail[0].ts] + tail
                return tuple(merged[-keep:])
    return tuple((await closed(limit))[-keep:])


async def read_symbol_row(
    exchange: Any,
    symbol: str,
    now_ms: int,
    series: dict[tuple[str, str], tuple[Candle, ...]],
) -> dict:
    """Read ``symbol``'s three series into ``series`` and return its snapshot row."""
    rule = recipe.rule_for(symbol)
    got: list[tuple[Candle, ...]] = []
    for timeframe, limit in (
        (recipe.QUARTER_TIMEFRAME, recipe.QUARTER_LIMIT),
        (rule.history_timeframe, rule.history_limit),
        (recipe.TREND_TIMEFRAME, recipe.TREND_CANDLE_LIMIT),
    ):
        key = (symbol, timeframe)
        series[key] = await read_series(
            exchange, symbol, timeframe, limit, now_ms, series.get(key, ()))
        got.append(series[key])
    quarter, history, trend = got
    # Decimal arithmetic over a few hundred bars, and the walk that dates a
    # flip repeats it: off the event loop.
    return await asyncio.to_thread(
        read_row, symbol, history=history, quarter=quarter, trend_candles=trend, now_ms=now_ms)


async def refresh_feed(
    state: FeedState,
    get_exchange: Callable[[], Awaitable[Any]],
    *,
    now_ms: int | None = None,
    record_path: Path | None = None,
    on_record: OnRecord | None = None,
) -> dict:
    """Make the reading for the current 15m close and return its snapshot.

    Symbols already read for this close are not asked again; when every one
    was read, the held snapshot is returned as it is. Two callers at once
    share one reading. Never raises for a symbol that could not be read.

    ``on_record`` is awaited with ``(close_ms, rows, flips)`` each time a
    reading is put on the flip record, before its flips are held for the
    announcer: a receipt minted there exists before anybody is told. It may
    annotate the flips. A hook that raises, or that takes longer than
    ``RECORD_HOOK_TIMEOUT_S``, costs no flip; the class is logged.
    """
    async with state.lock:
        now = wall_clock_ms() if now_ms is None else now_ms
        close_ms = last_closed_check(now) + recipe.CHECK_MS
        if state.close_ms != close_ms:
            state.close_ms, state.rows, state.reads = close_ms, {}, 0
        universe = recipe.universe()
        wanted = [s for s in universe if state.rows.get(s, {}).get("state") != STATE_READ]
        if not wanted and state.snapshot is not None:
            return state.snapshot

        try:
            exchange = await get_exchange()
        except Exception as exc:  # noqa: BLE001 - no client is every symbol unread
            fault = type(exc).__name__
            for symbol in wanted:
                state.rows[symbol] = unread_row(symbol, REASON_READ_FAILED, fault)
        else:
            gate = asyncio.Semaphore(CONCURRENCY)

            async def one(symbol: str) -> dict:
                async with gate:
                    try:
                        return await asyncio.wait_for(
                            read_symbol_row(exchange, symbol, now, state.series),
                            SYMBOL_TIMEOUT_S)
                    except Exception as exc:  # noqa: BLE001 - omit this one, keep the rest
                        return unread_row(symbol, REASON_READ_FAILED, type(exc).__name__)

            for row in await asyncio.gather(*(one(symbol) for symbol in wanted)):
                state.rows[row["symbol"]] = row
        state.reads += 1

        rows = [dict(state.rows[symbol]) for symbol in universe]
        try:
            found = await asyncio.to_thread(record_reading, rows, path=record_path)
        except (StoreUnreadable, OSError) as exc:
            state.flip_error = type(exc).__name__
        else:
            state.flip_error = None
            by_symbol = {row["symbol"]: row for row in rows}
            fresh = [{**flip, "as_of_ms": close_ms, "row": dict(by_symbol[flip["symbol"]])}
                     for flip in found]
            if on_record is not None:
                try:
                    await asyncio.wait_for(on_record(close_ms, rows, fresh), RECORD_HOOK_TIMEOUT_S)
                except Exception as exc:  # noqa: BLE001 - a hook's fault is not a lost flip
                    logger.warning("v2.1 record hook failed: %s", type(exc).__name__)
            state.flips.extend(fresh)
            del state.flips[:-MAX_PENDING_FLIPS]
        state.snapshot = build_snapshot(rows, now)
        counts = state.snapshot["counts"]
        if counts["read"] > 0:
            state.read_close_ms = close_ms
        logger.info("v2.1 reading %d of close %d: %d read, %d unread, %d flip(s) waiting%s",
                    state.reads, close_ms, counts["read"], counts["unread"], len(state.flips),
                    "" if state.flip_error is None else f", flip record {state.flip_error}")
        return state.snapshot


def take_flips(state: FeedState) -> list[dict]:
    """Hand over the flips that are on record and not announced yet."""
    taken, state.flips = state.flips, []
    return taken


def feed_fault(state: FeedState, now_ms: int) -> str | None:
    """Why the feed cannot vouch for "no flip" at ``now_ms``; ``None`` when it can.

    * The flip record could not be used: flips are being seen and not
      announced.
    * The loop runs and no symbol has been read for a whole 15m close, or
      since it started. A reading in which every symbol is unread counts as
      no reading.

    A state no loop runs on has no fault: nothing claimed to be reading.
    """
    if state.flip_error is not None:
        return f"the v2.1 flip record could not be used ({state.flip_error})"
    if state.started_ms is None:
        return None
    if state.read_close_ms is None:
        if now_ms - state.started_ms > FIRST_READING_GRACE_MS:
            return "the v2.1 feed has read no market since it started"
        return None
    if now_ms > state.read_close_ms + FRESH_FOR_MS:
        return "the v2.1 feed has not read a market for more than one 15m close"
    return None


def next_read_at_ms(now_ms: int, close_ms: int, reads: int, unread: int) -> int:
    """When to read next, after ``reads`` readings of the close at ``close_ms``.

    With symbols still unread: after the next retry delay, a few times. A
    complete reading, or one out of retries, waits for the next close. A retry
    never lands after the read of the next close.
    """
    after_next_close = close_ms + recipe.CHECK_MS + READ_DELAY_MS
    if unread > 0 and 1 <= reads <= len(RETRY_DELAYS_MS):
        return min(now_ms + RETRY_DELAYS_MS[reads - 1], after_next_close)
    return after_next_close


async def run_feed(
    state: FeedState,
    get_exchange: Callable[[], Awaitable[Any]],
    *,
    on_reading: Callable[[dict], Awaitable[None]] | None = None,
    record_path: Path | None = None,
    on_record: OnRecord | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Read now, then after every 15m close, until cancelled.

    ``on_reading`` is awaited with each new snapshot, ``on_record`` as
    :func:`refresh_feed` says. Neither a pass nor a callback ends the loop by
    raising; the class of what was raised is logged, never its message.
    """
    announced: dict | None = None
    if state.started_ms is None:
        state.started_ms = wall_clock_ms()
    while True:
        failed = False
        try:
            snapshot = await refresh_feed(state, get_exchange, record_path=record_path,
                                          on_record=on_record)
        except Exception as exc:  # noqa: BLE001 - the loop outlives one bad pass
            failed = True
            logger.warning("v2.1 feed pass failed: %s", type(exc).__name__)
        else:
            if on_reading is not None and snapshot is not announced:
                announced = snapshot
                try:
                    await on_reading(snapshot)
                except Exception as exc:  # noqa: BLE001 - a reader's fault is not the feed's
                    logger.warning("v2.1 reading could not be handed on: %s",
                                   type(exc).__name__)
        now = wall_clock_ms()
        if failed or state.close_ms is None or state.snapshot is None:
            wake = now + RETRY_DELAYS_MS[0]
        else:
            wake = next_read_at_ms(
                now, state.close_ms, state.reads, state.snapshot["counts"]["unread"])
        await sleep(max(1.0, (wake - now) / 1000))

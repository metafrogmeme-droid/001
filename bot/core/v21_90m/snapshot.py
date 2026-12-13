"""The 90m snapshot: one row per pair, facts only, no price, no order.

What the Telegram text, the card and the website are drawn from. A read row
carries:

* ``ut_side``: what the UT Bot reads now on the 90m bars;
* ``side``: the side the strategy stands on, from the replayed state machine
  (``signal.replay_strategy``);
* ``signal_state``: ``fresh`` (a flip inside its 30 minute entry window),
  ``stale`` (the side stands, close-only), ``held_by_chop_gate`` or
  ``waits_next_bar`` (the UT Bot turned and the strategy has not), with
  ``pending`` naming which rule holds it;
* the 15m closes that say when: the flip, the first close of the side, the end
  of the entry window, and the first close the replay read;
* the 4h trend and the multiplier the UT Bot's side gets from it, the chop
  gate's slope and whether it holds.

A row that was not read carries the reason and nothing else: it never shows
a side. ``detail`` is the class of what went wrong, never its message.

No row carries a price, a size, a margin, a leverage or an order, and
:func:`assemble_snapshot` refuses a row with a key it does not publish. The
chart beside each read row is in R units around the latest close (1R is the
stop distance, three ATR): it shows the bars, the trail and the levels, and
no price.

Whether a flip is still an entry depends on the clock of whoever asks, so a
row holds its deadline and :func:`row_state_at` reads it against a time.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal, localcontext

from bot.core.v21.bars import Candle, last_closed_check
from bot.core.v21.indicators import DECIMAL_CONTEXT

from . import recipe
from .bars import newest_quarter_present, quarter_window
from .signal import (
    SIGNAL_STATES,
    STATE_FRESH,
    STATE_STALE,
    Reading,
    Unreadable,
    replay_strategy,
    trend_bias,
    trend_multiplier,
)
from .stats import RECORD_KEYS

SCHEMA_VERSION = 1
STRATEGY = "v2.1 90m"

STATE_READ = "read"
STATE_UNREAD = "unread"

#: The newest closed 15m candle is missing.
REASON_STALE_DATA = "stale_data"
#: Nobody handed this pair in.
REASON_NOT_READ = "not_read"
#: The candles could not be fetched, or were not candles.
REASON_READ_FAILED = "read_failed"

READ_ROW_KEYS = (
    "symbol", "base", "state",
    "ut_side", "side", "signal_state", "pending",
    "bar_ts", "bar_closed",
    "flip_at_ms", "first_seen_ms", "fresh_until_ms", "since_ms",
    "trend", "trend_multiplier",
    "slope", "gate_holds",
)
UNREAD_ROW_KEYS = ("symbol", "base", "state", "reason", "detail")
SNAPSHOT_KEYS = (
    "v", "strategy", "now_ms", "as_of_ms", "fresh_until_ms", "rows", "counts", "recipe", "charts",
    "record",
)
CHART_KEYS = ("unit", "bars_r", "closed", "trail_r")

#: A snapshot is current until the next 15m close, plus five minutes for the
#: read of that close to land.
FRESH_FOR_MS = recipe.CHECK_MS + 5 * recipe.MINUTE_MS

_FOUR_PLACES = Decimal("0.0001")


def _r_text(value: Decimal) -> str:
    return format(value.quantize(_FOUR_PLACES, rounding=ROUND_HALF_EVEN), "f")


def _slope_text(slope: Decimal | None) -> str | None:
    """Four places, cut rather than rounded: a slope the gate holds never prints at the gate."""
    if slope is None:
        return None
    return format(slope.quantize(_FOUR_PLACES, rounding=ROUND_DOWN), "f")


def _multiplier_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def missing_row(symbol: str, reason: str, detail: str | None = None) -> dict:
    """The row for a pair that could not be read: who, and why. No side."""
    return {
        "symbol": symbol,
        "base": recipe.base_asset(symbol),
        "state": STATE_UNREAD,
        "reason": reason,
        "detail": detail,
    }


def _chart(reading: Reading) -> dict:
    """The last closed bars and the forming one, in R around the latest close."""
    with localcontext(DECIMAL_CONTEXT):
        unit = recipe.STOP_ATR_MULT * reading.atr
        ref = reading.close
        bars = reading.series.bars
        keep = min(len(bars), recipe.CHART_CLOSED_BARS + 1)
        first = len(bars) - keep
        offset = recipe.ATR_PERIOD - 1        # the first bar the trail has a value on
        rows, trail = [], []
        for i in range(first, len(bars)):
            bar = bars[i]
            rows.append([bar.ts, *(_r_text((p - ref) / unit)
                                   for p in (bar.open, bar.high, bar.low, bar.close))])
            trail.append(None if i < offset else _r_text((reading.trails[i - offset] - ref) / unit))
    return {
        "unit": "R",
        "bars_r": rows,
        "closed": list(reading.series.closed[first:]),
        "trail_r": trail,
    }


def snapshot_row(
    symbol: str,
    *,
    quarters: Sequence[Candle],
    trend_candles: Sequence[Candle],
    now_ms: int,
) -> tuple[dict, dict | None]:
    """The row for ``symbol`` at ``now_ms`` and its chart (``None`` when unread)."""
    if not newest_quarter_present(quarter_window(quarters, now_ms), now_ms):
        return missing_row(symbol, REASON_STALE_DATA), None
    try:
        replay = replay_strategy(quarters, now_ms)
    except Unreadable as exc:
        return missing_row(symbol, exc.reason), None
    reading = replay.reading
    trend = trend_bias(trend_candles, now_ms)
    row = {
        "symbol": symbol,
        "base": recipe.base_asset(symbol),
        "state": STATE_READ,
        "ut_side": reading.side,
        "side": replay.side,
        "signal_state": replay.state,
        "pending": replay.pending,
        "bar_ts": reading.bar_ts,
        "bar_closed": reading.bar_closed,
        "flip_at_ms": replay.flip_at_ms,
        "first_seen_ms": replay.first_seen_ms,
        "fresh_until_ms": replay.fresh_until_ms,
        "since_ms": replay.since_ms,
        "trend": trend,
        # For the side the row shows, not the UT Bot's: a held or waiting
        # change is not the position, and a card prints this beside the side.
        "trend_multiplier": _multiplier_text(trend_multiplier(replay.side, trend)),
        "slope": _slope_text(reading.slope),
        "gate_holds": reading.gate_holds,
    }
    return row, _chart(reading)


def assemble_snapshot(
    rows: Iterable[Mapping], charts: Mapping[str, Mapping], now_ms: int, record: Mapping,
) -> dict:
    """The snapshot for a reading made at ``now_ms``, with the shadow record beside it.

    Every pair of the recipe appears once, in the recipe's order. One that
    was not handed in is named unread; it is not left out. A row for a pair
    the recipe does not list, a second row for the same pair, a row with a
    key that is not published, a state this code does not know, a chart for
    a pair with no read row, or a record that is not the stats reader's
    raises ``ValueError``.
    """
    if set(record) != set(RECORD_KEYS):
        raise ValueError("the record carries keys the snapshot does not publish")
    known = recipe.SYMBOLS
    by_symbol: dict[str, dict] = {}
    for row in rows:
        symbol = row.get("symbol")
        if symbol not in known:
            raise ValueError(f"not a pair of the recipe: {symbol!r}")
        if symbol in by_symbol:
            raise ValueError(f"two rows for {symbol}")
        state = row.get("state")
        expected: tuple[str, ...]
        if state == STATE_READ:
            expected = READ_ROW_KEYS
            if row.get("signal_state") not in SIGNAL_STATES:
                raise ValueError(f"{symbol}: unknown signal state")
        elif state == STATE_UNREAD:
            expected = UNREAD_ROW_KEYS
        else:
            raise ValueError(f"{symbol}: unknown row state {state!r}")
        if set(row) != set(expected):
            raise ValueError(f"{symbol}: the row carries keys the snapshot does not publish")
        by_symbol[symbol] = {key: row[key] for key in expected}
    published: dict[str, dict] = {}
    for symbol, chart in charts.items():
        if by_symbol.get(symbol, {}).get("state") != STATE_READ:
            raise ValueError(f"a chart for {symbol!r}, which has no read row")
        if set(chart) != set(CHART_KEYS):
            raise ValueError(f"{symbol}: the chart carries keys the snapshot does not publish")
        published[symbol] = {key: chart[key] for key in CHART_KEYS}
    ordered = [
        by_symbol[symbol] if symbol in by_symbol else missing_row(symbol, REASON_NOT_READ)
        for symbol in known
    ]
    read = sum(1 for row in ordered if row["state"] == STATE_READ)
    as_of_ms = last_closed_check(now_ms) + recipe.CHECK_MS
    return {
        "v": SCHEMA_VERSION,
        "strategy": STRATEGY,
        "now_ms": now_ms,
        "as_of_ms": as_of_ms,
        "fresh_until_ms": as_of_ms + FRESH_FOR_MS,
        "rows": ordered,
        "counts": {"symbols": len(ordered), "read": read, "unread": len(ordered) - read},
        "recipe": recipe.describe_recipe(),
        "charts": published,
        "record": {key: record[key] for key in RECORD_KEYS},
    }


def snapshot_current_at(snapshot: Mapping, now_ms: int) -> bool:
    """Whether ``snapshot`` is still the current reading at ``now_ms``: through
    ``fresh_until_ms`` and not after. A deadline that is not a time vouches for nothing."""
    until = snapshot.get("fresh_until_ms")
    return isinstance(until, int) and not isinstance(until, bool) and now_ms <= until


def row_state_at(row: Mapping, now_ms: int) -> str | None:
    """The row's signal state for a reader at ``now_ms``.

    A fresh row turns stale after its window. ``None`` when the row cannot
    say: an unread row, a state this code does not know, a fresh row with no
    deadline that is a time. Unreadable is never "fresh".
    """
    if row.get("state") != STATE_READ:
        return None
    state = row.get("signal_state")
    if not isinstance(state, str) or state not in SIGNAL_STATES:
        return None
    if state != STATE_FRESH:
        return state
    until = row.get("fresh_until_ms")
    if isinstance(until, bool) or not isinstance(until, int):
        return None
    return STATE_FRESH if now_ms <= until else STATE_STALE

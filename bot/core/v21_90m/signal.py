"""The 90m signal: one reading per 15m close, and the strategy's state machine.

:func:`read_check` is what the live checker computes for one pair at one 15m
close: the UT Bot's side on the 90m bars (long while the close is above the
trail, short otherwise, a tie included), the ATR and the trail, the chop-gate
slope on the closed bars, and whether the gate would hold a flip.
:func:`flip_first_seen` is the checker's replay of the forming bar: the 15m
close from which the side has stood. ``tests/test_v21_90m_parity.py`` holds
both to the checker's answers.

The live routine keeps a state per pair (the side it stands on, the bar it
last flipped on) and changes it only on a flip: a change of side that the
chop gate does not hold, at most one per 90m bar. Which flip the strategy
took depends on that path, so this view walks it: :func:`replay_strategy`
reads the last :data:`recipe.REPLAY_CHECKS` closes before this one and runs
the same rules (:func:`walk_checks`). It writes nothing and remembers
nothing; the same candles give the same answer after a restart. A change the
gate held for longer than the replay shows as the side already standing.

Two answers differ from the checker's on purpose, both toward saying less:
a market whose ATR is zero (nothing moved) is not read rather than called
short, and a 4h trend whose newest closed bar is missing is not read rather
than read from older bars.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext

from bot.core.v21.bars import Candle
from bot.core.v21.indicators import DECIMAL_CONTEXT, ema, ut_bot, wilder_atr

from . import recipe
from .bars import NinetyBars, ninety_bars, quarter_window, trend_window

REASON_INSUFFICIENT_HISTORY = "insufficient_history"
#: Enough bars, and nothing in them moved: no side to name.
REASON_NO_SIGNAL = "no_signal"

#: The side the UT Bot reads is not the strategy's side yet, because...
PENDING_CHOP_GATE = "chop_gate"      # ...the chop gate holds the flip.
PENDING_NEXT_BAR = "next_bar"        # ...the strategy already flipped on this 90m bar.

#: A flip inside its entry window.
STATE_FRESH = "fresh"
#: The side stands, and its entry window has passed (or began before the replay).
STATE_STALE = "stale"
#: The UT Bot turned, and the chop gate holds the flip.
STATE_HELD = "held_by_chop_gate"
#: The UT Bot turned again inside the bar the strategy flipped on.
STATE_WAITS = "waits_next_bar"
SIGNAL_STATES = (STATE_FRESH, STATE_STALE, STATE_HELD, STATE_WAITS)


class Unreadable(ValueError):
    """The candles hold no reading; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Reading:
    """The checker's answer for one pair at one 15m close.

    ``trail`` is the UT Bot's trailing line, not a protective stop. ``trails``
    is that line on every bar of ``series`` from the first one with an ATR.
    """

    bar_ts: int
    bar_closed: bool
    bars: int
    close: Decimal
    atr: Decimal
    trail: Decimal
    side: str
    slope: Decimal | None
    gate_holds: bool
    window: tuple[Candle, ...]
    series: NinetyBars
    trails: tuple[Decimal, ...]


@dataclass(frozen=True, slots=True)
class Step:
    """One 15m close of the walk: what the reading said there."""

    at_ms: int
    side: str
    bar_ts: int
    gate_holds: bool


@dataclass(frozen=True, slots=True)
class Walk:
    """Where the state machine stands after the last step.

    ``flip_index`` is the step the strategy last flipped on, ``None`` when its
    side has stood since before the first step. ``pending`` says why the last
    step's side is not ``side``, ``None`` when they agree.
    """

    side: str
    flip_index: int | None
    pending: str | None


@dataclass(frozen=True, slots=True)
class Replay:
    """The strategy for one pair now.

    ``reading`` is the UT Bot now; ``side`` is the side the strategy stands
    on. ``flip_at_ms`` is the 15m close the strategy flipped to it on, and
    ``first_seen_ms`` the close from which that side stood (the gate can hold
    a flip after the side turned); both are ``None`` when the flip came before
    ``since_ms``, the first close replayed. ``fresh_until_ms`` is the end of
    the entry window, ``None`` when there is no open window to report.
    """

    reading: Reading
    side: str
    pending: str | None
    flip_at_ms: int | None
    first_seen_ms: int | None
    since_ms: int
    state: str
    fresh_until_ms: int | None


def _side(close: Decimal, trail: Decimal) -> str:
    """The checker's rule: long while the close is above the trail."""
    return recipe.LONG if close > trail else recipe.SHORT


def _side_of(bars: Sequence[Candle]) -> str:
    last = ut_bot(bars, recipe.KV, recipe.ATR_PERIOD)[-1]
    return _side(last.close, last.stop)


def gate_holds(slope: Decimal | None) -> bool:
    """Whether the chop gate holds a flip: strictly below the threshold. No slope, no gate."""
    return slope is not None and slope < recipe.SLOPE_GATE


def chop_slope(series: NinetyBars) -> Decimal | None:
    """``|EMA20 now - EMA20 three bars back| / ATR14`` on the closed bars.

    Only the forming bar is dropped; a short bar from a gap, or the window's
    partial first bar, stays, as it does for the UT Bot. ``None`` with too few
    closed bars or a zero ATR: the gate then does not apply.
    """
    bars = list(series.bars)
    if bars and not series.closed[-1]:
        bars.pop()
    if len(bars) < max(recipe.ATR_PERIOD, recipe.SLOPE_LOOKBACK + 1):
        return None
    atr = wilder_atr(bars, recipe.ATR_PERIOD)[-1]
    if atr is None or atr == 0:
        return None
    averages = ema([b.close for b in bars], recipe.SLOPE_EMA_LEN)
    with localcontext(DECIMAL_CONTEXT):
        return abs(averages[-1] - averages[-1 - recipe.SLOPE_LOOKBACK]) / atr


def trend_bias(candles: Sequence[Candle], now_ms: int) -> str | None:
    """The 4h trend at ``now_ms``: long when EMA20 >= EMA50 on the closed bars.

    ``None`` with fewer than 55 closed bars or when the bar that closed most
    recently is missing. Unread is its own answer; it is neither side.
    """
    window = trend_window(candles, now_ms)
    if len(window) < recipe.TREND_MIN_BARS:
        return None
    newest = now_ms // recipe.FOUR_HOUR_MS * recipe.FOUR_HOUR_MS - recipe.FOUR_HOUR_MS
    if window[-1].ts != newest:
        return None
    closes = [c.close for c in window]
    fast = ema(closes, recipe.TREND_EMA_FAST)[-1]
    slow = ema(closes, recipe.TREND_EMA_SLOW)[-1]
    return recipe.LONG if fast >= slow else recipe.SHORT


def trend_multiplier(side: str, trend: str | None) -> Decimal | None:
    """1.0 with the 4h trend, 0.5 against it, ``None`` when the trend was not read."""
    if trend is None:
        return None
    return recipe.TREND_MULT_WITH if side == trend else recipe.TREND_MULT_AGAINST


def read_check(quarters: Sequence[Candle], now_ms: int) -> Reading:
    """The reading at ``now_ms`` from the closed 15m candles in ``quarters``.

    Raises :class:`Unreadable` with too few bars for the signal and its
    first-seen replay, or when nothing in the window moved.
    """
    window = quarter_window(quarters, now_ms)
    series = ninety_bars(window, now_ms)
    if len(series.bars) < recipe.MIN_SIGNAL_BARS + 1:
        raise Unreadable(REASON_INSUFFICIENT_HISTORY)
    points = ut_bot(series.bars, recipe.KV, recipe.ATR_PERIOD)
    last = points[-1]
    if last.atr <= 0:
        raise Unreadable(REASON_NO_SIGNAL)
    slope = chop_slope(series)
    return Reading(
        bar_ts=last.ts,
        bar_closed=series.closed[-1],
        bars=len(series.bars),
        close=last.close,
        atr=last.atr,
        trail=last.stop,
        side=_side(last.close, last.stop),
        slope=slope,
        gate_holds=gate_holds(slope),
        window=tuple(window),
        series=series,
        trails=tuple(p.stop for p in points),
    )


def flip_first_seen(reading: Reading, now_ms: int) -> int:
    """The 15m close from which ``reading``'s side has stood, without a break.

    The checker's replay: the forming bar is rebuilt one closed 15m candle at
    a time and the side read on each. When the side already stood on the
    closed bars alone, it stood from the bar's open.
    """
    bars = reading.series.bars
    bar_ts = bars[-1].ts
    closed = list(bars[:-1])
    quarters = [c for c in reading.window if c.ts >= bar_ts]
    seen: list[tuple[int, str]] = []
    for k in range(len(quarters)):
        group = quarters[: k + 1]
        forming = Candle(
            ts=bar_ts,
            open=group[0].open,
            high=max(c.high for c in group),
            low=min(c.low for c in group),
            close=group[-1].close,
        )
        seen.append((group[-1].ts + recipe.CHECK_MS, _side_of([*closed, forming])))
    start = len(seen)
    for i in range(len(seen) - 1, -1, -1):
        if seen[i][1] != reading.side:
            break
        start = i
    if start >= len(seen):
        return now_ms
    if start == 0:
        return bar_ts if _side_of(closed) == reading.side else seen[0][0]
    return seen[start][0]


def walk_checks(steps: Sequence[Step]) -> Walk:
    """The live routine's state machine over ``steps``, the first one its seed.

    A change of side is a flip unless the strategy already flipped on that
    90m bar (asked first, as the checker asks it) or the chop gate holds it.
    A change that is not a flip leaves the state as it was, so the next close
    tries it again.
    """
    if not steps:
        raise ValueError("a walk needs at least its seed")
    side = steps[0].side
    flip_bar: int | None = None
    flip_index: int | None = None
    pending: str | None = None
    for index, step in enumerate(steps[1:], start=1):
        pending = None
        if step.side == side:
            continue
        if step.bar_ts == flip_bar:
            pending = PENDING_NEXT_BAR
        elif step.gate_holds:
            pending = PENDING_CHOP_GATE
        else:
            side, flip_bar, flip_index = step.side, step.bar_ts, index
    return Walk(side=side, flip_index=flip_index, pending=pending)


def entry_window_state(first_seen_ms: int | None, now_ms: int) -> str:
    """Fresh through the 30th minute after the side was first seen; stale after.

    A side with no known first close opens nothing.
    """
    if first_seen_ms is None:
        return STATE_STALE
    until = first_seen_ms + recipe.STALE_FLIP_MAX_AGE_MINUTES * recipe.MINUTE_MS
    return STATE_FRESH if now_ms <= until else STATE_STALE


def replay_strategy(quarters: Sequence[Candle], now_ms: int) -> Replay:
    """The strategy at ``now_ms``, walked from the closes before it.

    ``quarters`` must reach :data:`recipe.REPLAY_CHECKS` closes further back
    than one reading's window; a close the candles cannot read is left out of
    the walk. Raises :class:`Unreadable` when the reading now cannot be made.
    """
    current = read_check(quarters, now_ms)
    last_close = now_ms // recipe.CHECK_MS * recipe.CHECK_MS
    kept: list[tuple[Step, Reading]] = []
    for back in range(recipe.REPLAY_CHECKS, 0, -1):
        at = last_close - back * recipe.CHECK_MS
        try:
            reading = read_check(quarters, at)
        except Unreadable:
            continue
        kept.append((Step(at, reading.side, reading.bar_ts, reading.gate_holds), reading))
    kept.append((Step(now_ms, current.side, current.bar_ts, current.gate_holds), current))
    walk = walk_checks([step for step, _ in kept])
    flip_at: int | None = None
    first_seen: int | None = None
    if walk.flip_index is not None:
        step, reading = kept[walk.flip_index]
        flip_at, first_seen = step.at_ms, flip_first_seen(reading, step.at_ms)
    if walk.pending == PENDING_CHOP_GATE:
        state = STATE_HELD
    elif walk.pending == PENDING_NEXT_BAR:
        state = STATE_WAITS
    else:
        state = entry_window_state(first_seen, now_ms)
    fresh_until = None
    if state == STATE_FRESH and first_seen is not None:
        fresh_until = first_seen + recipe.STALE_FLIP_MAX_AGE_MINUTES * recipe.MINUTE_MS
    return Replay(
        reading=current,
        side=walk.side,
        pending=walk.pending,
        flip_at_ms=flip_at,
        first_seen_ms=first_seen,
        since_ms=kept[0][0].at_ms,
        state=state,
        fresh_until_ms=fresh_until,
    )

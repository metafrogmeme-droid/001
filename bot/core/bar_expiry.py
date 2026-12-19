"""When a scanner limit stops resting: on a bar close, not on a stopwatch.

A scan reads CLOSED 4h bars, so its signal belongs to a bar. The limit it
rests used to expire four hours after the wall-clock instant it was made,
which is a different moment for every scan and lines up with nothing the
signal was read from. Bar-tied, it expires **at the close of the first full
4h bar that opens at or after the signal**:

    signal 09:30 UTC  -> the forming bar is 08:00-12:00, the next full bar is
                         12:00-16:00, so the limit rests until 16:00
    signal 12:00 UTC  -> the bar opening now is the full bar: until 16:00
    signal 11:59 UTC  -> until 16:00

So the limit always rests at least one whole bar (4h) and less than two (8h),
and it always ends on a bar close. Bars are UTC-aligned from the epoch, as
the venue's are.

THE OTHER READING, AND WHY IT IS NOT THIS ONE. "The next full bar after the
signal bar" can also be read with the signal bar as the last CLOSED bar, which
would end the limit at the close of the bar now forming: between zero and four
hours, and a few minutes for a scan made late in a bar. A limit that can
expire minutes after it is placed is not the rule anybody asked for, so the
forming bar's remainder is not counted as the full bar.

Pure: no clock is read here. The caller says when the signal was.
"""

from __future__ import annotations

import math

#: The scanner's bar: four hours, in seconds.
SCAN_BAR_SEC = 14400

#: What a row carries to say which rule its deadline came from.
BAR_TIED = "bar_tied"
WALL_CLOCK = "wall_clock"


def bar_tied_expiry_ts(signal_ts: float, bar_sec: int = SCAN_BAR_SEC) -> float:
    """The epoch second a limit signalled at ``signal_ts`` stops resting."""
    bar = int(bar_sec)
    if bar <= 0:
        raise ValueError("a bar has a positive length")
    ts = float(signal_ts)
    if not math.isfinite(ts) or ts < 0:
        raise ValueError("a signal has a time")
    first_full_open = math.ceil(ts / bar) * bar
    return float(first_full_open + bar)


def bar_tied_horizon_sec(now_ts: float, bar_sec: int = SCAN_BAR_SEC) -> float:
    """Seconds from ``now_ts`` to the deadline of a limit placed at ``now_ts``."""
    return bar_tied_expiry_ts(now_ts, bar_sec) - float(now_ts)

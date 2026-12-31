"""The v2.1 90m recipe, written down once.

Source of truth for the signal: the live checker ``rcbot_check.py`` in mode
``90m_ib`` (md5 ``e59666e5958f01f831f591cdf97fa081``), live from 13 Dec 2026,
07:27 UTC (08:27 CET):

* UT Bot, ``kv = 1.0`` on Wilder's ATR(14), on UTC-aligned 90m bars built
  from closed 15m candles. The bar still forming counts, and the signal is
  read on every 15m close. The window is the last 400 closed 15m candles, so
  the oldest 90m bar may be partial; it is kept.
* The side is long while the close is above the trail, short otherwise.
* 4h trend: EMA20 against EMA50 on the last 120 closed 4h bars, each seeded
  with the first close. Long when EMA20 >= EMA50. The checker needs 55 bars.
  The multiplier is 1.0 with the trend and 0.5 against it. With no readable
  trend the checker reads nothing for the pair; this view shows the side and
  says the trend could not be read, with no multiplier.
* Chop gate: slope = |EMA20 now - EMA20 three closed bars back| / ATR14, on
  closed 90m bars only. A flip, an open from flat included, waits while the
  slope is strictly below 0.15, and is tried again on the next 15m close.
* One flip per 90m bar.

Not in the checker; from the live routine notes (the run log of 2 Dec 2026
and the cut-over hand-over): a mark-price stop 3 ATR from the entry, a
post-only take-profit on 50% of the position, the rest closing on the next
flip. The ATR is the 90m ATR. A flip is an entry for 30 minutes from the
first 15m close of the new side, close-only after. The take-profit was 5 ATR
from the entry in those notes; the live rule export of 30 Dec 2026 has it at
6 ATR, for the full position only when half is below the venue's minimum.

Everything else in the package reads these names, and the text on a card or
a page comes from :func:`describe_recipe`. A number is written here and
nowhere else. The 18 pairs, the 15m check and the two sides are the 4h
package's own (``bot.core.v21.recipe``): one list, not two.

Leverage, margin and size belong to an account, not to the strategy, and
are not described here.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

from bot.core.v21 import recipe as v21_recipe

MINUTE_MS = v21_recipe.MINUTE_MS
CHECK_MS = v21_recipe.CHECK_MS
FOUR_HOUR_MS = v21_recipe.FOUR_HOUR_MS
LONG = v21_recipe.LONG
SHORT = v21_recipe.SHORT

#: The 18 crypto pairs, in the board's order.
SYMBOLS: tuple[str, ...] = v21_recipe.CRYPTO_SYMBOLS
base_asset = v21_recipe.base_asset

BAR_MINUTES = 90
BAR_MS = BAR_MINUTES * MINUTE_MS
#: A 90m bar is complete when it holds this many 15m candles.
QUARTERS_PER_BAR = BAR_MS // CHECK_MS
QUARTER_TIMEFRAME = "15m"
TREND_TIMEFRAME = "4h"

#: Closed 15m candles one reading looks at.
WINDOW_QUARTERS = 400
KV = Decimal("1.0")
ATR_PERIOD = 14
#: The checker refuses fewer bars than this.
MIN_SIGNAL_BARS = ATR_PERIOD + 5

TREND_BARS = 120
TREND_MIN_BARS = 55
TREND_EMA_FAST = 20
TREND_EMA_SLOW = 50
TREND_MULT_WITH = Decimal("1.0")
TREND_MULT_AGAINST = Decimal("0.5")

SLOPE_GATE = Decimal("0.15")
SLOPE_EMA_LEN = 20
SLOPE_LOOKBACK = 3

STOP_ATR_MULT = Decimal("3")
#: Read by this package's words and its chart's target line only: no level of
#: a row and no order is computed from it. The 4h package's own
#: (``bot.core.v21.recipe.TP_ATR_MULT``) prices levels and orders;
#: ``tests/test_v21_manual.py`` holds the two to the one figure /v21 help states.
TP_ATR_MULT = Decimal("6")
#: The share of the position the take-profit closes.
TP_FRACTION = Decimal("0.5")

#: A flip older than this, from the first 15m close of the new side, opens nothing.
STALE_FLIP_MAX_AGE_MINUTES = 30

#: 15m closes the view replays before the current one to know which flip
#: the strategy took (the gate makes the side depend on the path). A flip the
#: gate held for longer than this shows as the side already standing.
REPLAY_CHECKS = 16
#: Closed 90m bars a card draws, beside the one still forming.
CHART_CLOSED_BARS = 40

#: When the live bot switched to this recipe.
LIVE_SINCE_MS = int(datetime(2026, 12, 13, 7, 27, tzinfo=UTC).timestamp() * 1000)
#: The live bot's own clock zone in December, for the one date the copy names.
_CET = timezone(timedelta(hours=1), "CET")

MINUS = "−"


def _plain(value: Decimal) -> str:
    """``3`` for ``3.0``, ``0.5`` for ``0.5``."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def tp_r_multiple() -> Decimal:
    """The take-profit in R: its ATR multiple over the stop's (1R is the stop distance)."""
    return TP_ATR_MULT / STOP_ATR_MULT


def live_since_text() -> str:
    """``13 Dec 2026, 08:27 CET``."""
    at = datetime.fromtimestamp(LIVE_SINCE_MS / 1000, _CET)
    return f"{at.day} {at.strftime('%b %Y, %H:%M')} CET"


def describe_recipe() -> dict:
    """The recipe as facts and as the lines a card or a page prints.

    Built from the constants on every call, so the text cannot disagree with
    the numbers the signal is computed from.
    """
    check = f"{CHECK_MS // MINUTE_MS}m"
    bar = f"{BAR_MINUTES}m"
    trend_bar = f"{FOUR_HOUR_MS // (60 * MINUTE_MS)}h"
    tp_r = tp_r_multiple().quantize(Decimal("0.01"))
    stop_r = f"{MINUS}{Decimal(1).quantize(Decimal('0.1'))}R"
    tp1_r = f"+{tp_r}R"
    percent = _plain(TP_FRACTION * 100)
    since = live_since_text()
    lines = [
        f"UT Bot (kv {KV}, ATR {ATR_PERIOD}) on UTC {bar} bars built from closed {check} candles, "
        f"read on every {check} close: the bar still forming counts.",
        f"Each reading looks at the last {WINDOW_QUARTERS} closed {check} candles.",
        f"{trend_bar} trend: EMA{TREND_EMA_FAST} against EMA{TREND_EMA_SLOW} on the last {TREND_BARS} "
        f"closed {trend_bar} bars. Multiplier {TREND_MULT_WITH} with the trend, {TREND_MULT_AGAINST} "
        f"against it.",
        f"Chop gate: a flip waits while the EMA{SLOPE_EMA_LEN} moved less than {SLOPE_GATE} ATR over "
        f"the last {SLOPE_LOOKBACK} closed {bar} bars. It is tried again on the next {check} close.",
        f"One flip per {bar} bar.",
        f"Stop {_plain(STOP_ATR_MULT)} ATR from the entry ({stop_r}). Take-profit: a post-only limit "
        f"for {percent}% of the position at {_plain(TP_ATR_MULT)} ATR ({tp1_r}), or for the full "
        f"position if half is below the minimum; the rest closes on the next flip.",
        f"A flip is an entry for {STALE_FLIP_MAX_AGE_MINUTES} minutes from the first {check} close "
        f"of the new side. After that it is close-only.",
        f"The {len(SYMBOLS)} crypto pairs only. The live strategy runs this recipe from {since}.",
    ]
    return {
        "name": "v2.1 90m",
        "signal": {"kind": "ut_bot", "kv": str(KV), "atr_period": ATR_PERIOD},
        "bar_minutes": BAR_MINUTES,
        "check_minutes": CHECK_MS // MINUTE_MS,
        "window_quarters": WINDOW_QUARTERS,
        "symbols": [base_asset(s) for s in SYMBOLS],
        "trend": {
            "bar_minutes": FOUR_HOUR_MS // MINUTE_MS,
            "bars": TREND_BARS,
            "ema_fast": TREND_EMA_FAST,
            "ema_slow": TREND_EMA_SLOW,
            "with_trend": str(TREND_MULT_WITH),
            "against_trend": str(TREND_MULT_AGAINST),
        },
        "chop_gate": {"threshold": str(SLOPE_GATE), "ema": SLOPE_EMA_LEN, "lookback": SLOPE_LOOKBACK},
        "stop_atr_mult": str(STOP_ATR_MULT),
        "tp_atr_mult": str(TP_ATR_MULT),
        "tp_fraction": str(TP_FRACTION),
        "tp_r": str(tp_r_multiple().quantize(Decimal("0.0001"))),
        "stale_flip_max_age_minutes": STALE_FLIP_MAX_AGE_MINUTES,
        "replay_checks": REPLAY_CHECKS,
        "live_since_ms": LIVE_SINCE_MS,
        # The same numbers as a card writes them, so no card formats its own.
        "labels": {
            "bar": bar,
            "check": check,
            "trend_bar": trend_bar,
            "stop_atr": _plain(STOP_ATR_MULT),
            "tp_atr": _plain(TP_ATR_MULT),
            "tp_percent": percent,
            "stop_r": stop_r,
            "tp1_r": tp1_r,
            "gate": str(SLOPE_GATE),
            "with_trend": _plain(TREND_MULT_WITH),
            "against_trend": _plain(TREND_MULT_AGAINST),
            "entry_minutes": str(STALE_FLIP_MAX_AGE_MINUTES),
            "live_since": since,
        },
        "lines": lines,
    }

"""The v2.1 recipe that runs live, written down once.

As of 2 Dec 2026, 17:49 CET (confirmed against live on 5 Dec):

* UT Bot, ``kv = 1.0`` on Wilder's ATR(14), on UTC 4h bars for crypto. The
  bar that is still forming counts: it is built from the 15m candles that have
  closed, and the signal is read on every 15m close.
* 4h trend: EMA20 against EMA50 on closed 4h bars. The multiplier is 1.0
  with the trend and 0.5 against it (or with no readable trend).
* Mark-price stop 3 ATR from the entry.
* Take-profit on 50% of the position, post-only, 5 ATR from the entry. Live
  has since moved its own to 6 ATR: see ``LIVE_TP_ATR_MULT`` below.
* Entries are maker-first.
* A flip is an entry for 30 minutes, counted from the first 15m close on which
  the new side appeared. After that it closes the old side and opens nothing.
* Non-crypto reads closed 120m bars and is close-only.

Everything else in the package reads these names at call time
(``recipe.TP_ATR_MULT``, never a copy made at import), and the text on a card
or a page comes from :func:`describe_recipe`. A number is written here and
nowhere else.

This module describes what live does. Nothing in the package places an order.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

MINUTE_MS = 60_000
#: The signal is read once per closed 15m candle.
CHECK_MS = 15 * MINUTE_MS
HOUR_MS = 60 * MINUTE_MS
FOUR_HOUR_MS = 4 * HOUR_MS

LONG = "long"
SHORT = "short"

#: Read on every 15m close, including the bar that is still forming.
INTRABAR = "intrabar"
#: Read on closed bars only.
BAR_CLOSE = "bar_close"

TIER_CRYPTO = "crypto"
TIER_NON_CRYPTO = "non_crypto"

#: The 18 crypto pairs live trades, in the order a board is read: BTC first.
#: The live profile holds the same 18 in another order. The order means
#: nothing to a signal; it is the order of the board, and of the rows a
#: visitor is shown as the sample.
CRYPTO_SYMBOLS: tuple[str, ...] = (
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "AVAXUSDT", "LINKUSDT",
    "DOTUSDT", "ARBUSDT", "UNIUSDT", "WIFUSDT", "APTUSDT", "ADAUSDT",
    "NEARUSDT", "SUIUSDT", "HYPEUSDT", "ENAUSDT", "ONDOUSDT", "ZECUSDT",
)
#: Stocks, metals and gas on the same venue: read, never opened.
NON_CRYPTO_SYMBOLS: tuple[str, ...] = (
    "AMDUSDT", "NVDAUSDT", "NATGASUSDT",
    "XAUUSDT", "XAGUSDT", "QQQUSDT", "TSLAUSDT", "COINUSDT",
)

CRYPTO_BAR_MINUTES = 240
CRYPTO_EVALUATION = INTRABAR
NON_CRYPTO_BAR_MINUTES = 120
NON_CRYPTO_EVALUATION = BAR_CLOSE
#: Closed signal bars are aggregated from 1h candles (the venue has no 2h
#: candle aligned the way the bars are, and one request shape serves both).
HISTORY_MINUTES = 60
HISTORY_TIMEFRAME = "1h"
QUARTER_TIMEFRAME = "15m"
TREND_TIMEFRAME = "4h"

KV = Decimal("1.0")
ATR_PERIOD = 14
#: Closed signal bars requested for warm-up: the most one 1000-candle page of
#: 1h candles gives a 4h bar.
WARMUP_BARS = 249
#: 15m candles requested for the forming bar.
QUARTER_LIMIT = 100

TREND_EMA_FAST = 20
TREND_EMA_SLOW = 50
#: Closed 4h bars the trend needs before it is trusted: twice the slow EMA.
TREND_MIN_BARS = TREND_EMA_SLOW * 2
#: 4h candles requested for the trend.
TREND_CANDLE_LIMIT = min(1000, TREND_EMA_SLOW * 6)
TREND_MULT_WITH = Decimal("1.0")
TREND_MULT_AGAINST = Decimal("0.5")

STOP_ATR_MULT = Decimal("3.0")
#: The take-profit multiple of the source at the commit the parity fixtures
#: record (2 Dec 2026). Every row's reference level is computed from it
#: (``signal.exit_levels``), and so is the take-profit of the two order paths
#: that read this recipe (``bot/core/v21_open.py``, ``bot/core/v21_trade/``).
#: Moving it moves those orders, which is the owner's decision, and needs the
#: parity fixtures rebuilt from the source.
TP_ATR_MULT = Decimal("5.0")
#: The share of the position the take-profit closes.
TP_FRACTION = Decimal("0.5")
#: Live's own take-profit multiple, from the live rule export of 30 Dec 2026:
#: a post-only limit for ``TP_FRACTION`` of the position this many ATR from
#: the entry, for the full position only when that share is below the venue's
#: minimum. Words only: :func:`describe_recipe` states it in the recipe's
#: lines, and no level and no order is computed from it.
LIVE_TP_ATR_MULT = Decimal("6.0")

#: A flip older than this, from the first 15m close of the new side, opens
#: nothing.
STALE_FLIP_MAX_AGE_MINUTES = 30


@dataclass(frozen=True, slots=True)
class SymbolRule:
    """How one symbol's signal bars are built and read."""

    tier: str
    bar_minutes: int
    evaluation: str
    bar_ms: int
    history_ms: int
    history_timeframe: str
    history_limit: int


def rule_for(symbol: str) -> SymbolRule:
    """The rule for ``symbol``. ``KeyError`` for a symbol the recipe does not list."""
    if symbol in CRYPTO_SYMBOLS:
        tier, minutes, evaluation = TIER_CRYPTO, CRYPTO_BAR_MINUTES, CRYPTO_EVALUATION
    elif symbol in NON_CRYPTO_SYMBOLS:
        tier, minutes, evaluation = TIER_NON_CRYPTO, NON_CRYPTO_BAR_MINUTES, NON_CRYPTO_EVALUATION
    else:
        raise KeyError(symbol)
    per_bar = minutes // HISTORY_MINUTES
    return SymbolRule(
        tier=tier,
        bar_minutes=minutes,
        evaluation=evaluation,
        bar_ms=minutes * MINUTE_MS,
        history_ms=HISTORY_MINUTES * MINUTE_MS,
        history_timeframe=HISTORY_TIMEFRAME,
        # The warm-up bars, plus one bar's worth for the bar still forming.
        history_limit=WARMUP_BARS * per_bar + per_bar,
    )


def universe() -> tuple[str, ...]:
    """Every symbol of the recipe: crypto first, then non-crypto."""
    return (*CRYPTO_SYMBOLS, *NON_CRYPTO_SYMBOLS)


def base_asset(symbol: str) -> str:
    """``BTC`` for ``BTCUSDT``."""
    return symbol[:-4] if symbol.endswith("USDT") else symbol


def _plain(value: Decimal) -> str:
    """``3`` for ``3.0``, ``0.5`` for ``0.5``: a multiplier as a person writes it."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _hours_or_minutes(minutes: int) -> str:
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def describe_recipe() -> dict:
    """The recipe as facts and as the lines a card or a page prints.

    Built from the constants on every call, so the text cannot disagree with
    the numbers the signal is computed from. One line is about live and not
    about a level drawn here: the take-profit line states ``LIVE_TP_ATR_MULT``,
    while ``tp_atr_mult`` and the ``tp_atr`` label stay the multiple the
    reference levels are drawn at, which a card prints beside each level.
    """
    percent = _plain(TP_FRACTION * 100)
    crypto_bar = _hours_or_minutes(CRYPTO_BAR_MINUTES)
    trend_bar = _hours_or_minutes(FOUR_HOUR_MS // MINUTE_MS)
    check = CHECK_MS // MINUTE_MS
    lines = [
        f"UT Bot (kv {KV}, ATR {ATR_PERIOD}) on UTC {crypto_bar} bars for crypto, read on every "
        f"{check}m close: the bar still forming is built from closed {check}m candles.",
        f"{trend_bar} trend: EMA{TREND_EMA_FAST} against EMA{TREND_EMA_SLOW}. Multiplier "
        f"{TREND_MULT_WITH} with the trend, {TREND_MULT_AGAINST} against it or with no readable "
        f"trend.",
        f"Stop on the mark price {_plain(STOP_ATR_MULT)} ATR from the entry.",
        f"Take-profit: a post-only limit for {percent}% of the position, "
        f"{_plain(LIVE_TP_ATR_MULT)} ATR from the entry (the full position if half is below the "
        f"minimum).",
        "Entries are maker-first.",
        f"A flip is an entry for {STALE_FLIP_MAX_AGE_MINUTES} minutes from the first {check}m "
        f"close of the new side. After that it is close-only.",
        f"Non-crypto reads closed {NON_CRYPTO_BAR_MINUTES}m bars and is close-only.",
    ]
    return {
        "name": "v2.1",
        "signal": {"kind": "ut_bot", "kv": str(KV), "atr_period": ATR_PERIOD},
        "check_minutes": check,
        "crypto": {
            "symbols": [base_asset(s) for s in CRYPTO_SYMBOLS],
            "bar_minutes": CRYPTO_BAR_MINUTES,
            "evaluation": CRYPTO_EVALUATION,
        },
        "non_crypto": {
            "symbols": [base_asset(s) for s in NON_CRYPTO_SYMBOLS],
            "bar_minutes": NON_CRYPTO_BAR_MINUTES,
            "evaluation": NON_CRYPTO_EVALUATION,
            "close_only": True,
        },
        "trend": {
            "bar_minutes": FOUR_HOUR_MS // MINUTE_MS,
            "ema_fast": TREND_EMA_FAST,
            "ema_slow": TREND_EMA_SLOW,
            "with_trend": str(TREND_MULT_WITH),
            "against_trend": str(TREND_MULT_AGAINST),
        },
        "stop_atr_mult": str(STOP_ATR_MULT),
        "tp_atr_mult": str(TP_ATR_MULT),
        "tp_fraction": str(TP_FRACTION),
        "stale_flip_max_age_minutes": STALE_FLIP_MAX_AGE_MINUTES,
        # The same numbers as a card writes them, so no card formats its own.
        "labels": {
            "crypto_bar": crypto_bar,
            "non_crypto_bar": f"{NON_CRYPTO_BAR_MINUTES}m",
            "trend_bar": trend_bar,
            "check": f"{check}m",
            "stop_atr": _plain(STOP_ATR_MULT),
            "tp_atr": _plain(TP_ATR_MULT),
            "tp_percent": percent,
        },
        "lines": lines,
    }

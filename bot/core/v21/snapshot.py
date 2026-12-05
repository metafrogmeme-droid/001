"""The v2.1 snapshot: one row per symbol, facts only, no order.

This is what the Telegram cards and the website are drawn from. A row that
was read carries a side, prices, a ratio and times. A row that was not read
carries the reason and nothing else: it never shows a side. No row carries a
size, a quantity, a margin, a leverage or an order type, and
:func:`build_snapshot` refuses a row with a key it does not publish.

``side`` is what the UT Bot says now. ``acted_side`` is the side on the flip
record once the reading was recorded there (``flips.record_reading``): live
acts on one flip per signal bar, so a second change inside the same bar leaves
the two different until the next bar. It is ``None`` until the reading was
recorded.

Whether a flip is still an entry depends on the clock of whoever asks, so the
row holds the deadline (``entry_open_until_ms``) and :func:`entry_state_at`
reads it against a time. A card drawn half an hour after the snapshot was
computed asks with its own clock. Whether the snapshot itself is still the
current reading is the same kind of question (:func:`is_current_at`).

The three readers at the end of this file are the answers every surface
gives. The website keeps a copy of each in ``app/lib/v21_signals.js``, and
``tests/test_v21_website_contract.py`` holds the copies to these.

Decimals cross the wire as text, twelve significant digits, never a float.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from decimal import ROUND_HALF_EVEN, Context, Decimal

from . import recipe
from .bars import Candle, last_closed_check
from .indicators import MIN_BARS_PER_PERIOD
from .signal import (
    CLOSE_ONLY_NON_CRYPTO,
    ENTRY_OPEN_AGE_UNKNOWN,
    entry_rule,
    evaluate_symbol,
    exit_levels,
    trend_multiplier,
    window_state,
)

SCHEMA_VERSION = 1
STRATEGY = "v2.1"

STATE_READ = "read"
STATE_UNREAD = "unread"

#: The newest closed candle the bars need is missing.
REASON_STALE_DATA = "stale_data"
#: Fewer bars than the signal needs.
REASON_INSUFFICIENT_HISTORY = "insufficient_history"
#: Enough current bars, and the UT Bot has no side on them (a flat market).
REASON_NO_SIGNAL = "no_signal"
#: Nobody handed this symbol in.
REASON_NOT_READ = "not_read"
#: The candles could not be fetched or were not candles. ``detail`` carries
#: the class of what went wrong, never its message.
REASON_READ_FAILED = "read_failed"

#: Crypto, first close known: an entry until ``entry_open_until_ms``.
ENTRY_RULE_WINDOW = "window"
#: Crypto, first close unknown: live does not hold the open back.
ENTRY_RULE_AGE_UNKNOWN = "age_unknown"
#: Non-crypto: never an entry.
ENTRY_RULE_NON_CRYPTO = "non_crypto_close_only"

READ_ROW_KEYS = (
    "symbol", "base", "tier", "state",
    "side", "prev_side", "bar_ts",
    "close", "atr", "atr_pct", "ut_trail",
    "trend", "trend_multiplier",
    "stop_ref", "take_profit_ref",
    "flip_first_close_ms", "flip_age_floor",
    "entry_rule", "entry_open_until_ms",
    "acted_side",
)
UNREAD_ROW_KEYS = ("symbol", "base", "tier", "state", "reason", "detail")
SNAPSHOT_KEYS = (
    "v", "strategy", "now_ms", "as_of_ms", "fresh_until_ms", "rows", "counts", "recipe",
)

#: A snapshot is current until the next 15m close, plus five minutes for the
#: read of that close to land.
FRESH_FOR_MS = recipe.CHECK_MS + 5 * recipe.MINUTE_MS

_WIRE_CONTEXT = Context(prec=12, rounding=ROUND_HALF_EVEN)


def decimal_text(value: Decimal) -> str:
    """``value`` as plain text: twelve significant digits, no exponent."""
    if not value.is_finite():
        raise ValueError("a snapshot carries finite numbers only")
    return format(_WIRE_CONTEXT.plus(value), "f")


def unread_row(symbol: str, reason: str, detail: str | None = None) -> dict:
    """The row for a symbol that could not be read: who, and why. No side."""
    rule = recipe.rule_for(symbol)
    return {
        "symbol": symbol,
        "base": recipe.base_asset(symbol),
        "tier": rule.tier,
        "state": STATE_UNREAD,
        "reason": reason,
        "detail": detail,
    }


def read_row(
    symbol: str,
    *,
    history: Sequence[Candle],
    quarter: Sequence[Candle],
    trend_candles: Sequence[Candle],
    now_ms: int,
) -> dict:
    """The snapshot row for ``symbol`` from its candles at ``now_ms``."""
    view = evaluate_symbol(
        symbol, history=history, quarter=quarter, trend_candles=trend_candles, now_ms=now_ms)
    if not view.fresh:
        return unread_row(symbol, REASON_STALE_DATA)
    signal = view.signal
    if signal is None or view.atr_pct is None:
        short = view.bars < recipe.ATR_PERIOD * MIN_BARS_PER_PERIOD
        return unread_row(symbol, REASON_INSUFFICIENT_HISTORY if short else REASON_NO_SIGNAL)
    levels = exit_levels(signal.side, signal.close, signal.atr)
    entry = entry_rule(symbol, history=history, quarter=quarter, now_ms=now_ms, side=signal.side)
    if entry.state == CLOSE_ONLY_NON_CRYPTO:
        rule_name = ENTRY_RULE_NON_CRYPTO
    elif entry.state == ENTRY_OPEN_AGE_UNKNOWN:
        rule_name = ENTRY_RULE_AGE_UNKNOWN
    else:
        rule_name = ENTRY_RULE_WINDOW
    return {
        "symbol": symbol,
        "base": recipe.base_asset(symbol),
        "tier": recipe.rule_for(symbol).tier,
        "state": STATE_READ,
        "side": signal.side,
        "prev_side": signal.prev_side,
        "bar_ts": signal.bar_ts,
        "close": decimal_text(signal.close),
        "atr": decimal_text(signal.atr),
        "atr_pct": decimal_text(view.atr_pct),
        "ut_trail": decimal_text(signal.stop),
        "trend": view.trend,
        "trend_multiplier": decimal_text(trend_multiplier(signal.side, view.trend)),
        "stop_ref": None if levels.stop is None else decimal_text(levels.stop),
        "take_profit_ref": (
            None if levels.take_profit is None else decimal_text(levels.take_profit)),
        "flip_first_close_ms": entry.first_close_ms,
        "flip_age_floor": entry.age_is_floor,
        "entry_rule": rule_name,
        "entry_open_until_ms": entry.open_until_ms,
        "acted_side": None,
    }


def build_snapshot(rows: Iterable[Mapping], now_ms: int) -> dict:
    """The snapshot for a reading made at ``now_ms``.

    Every symbol of the recipe appears once, in the recipe's order. One that
    was not handed in is named unread; it is not left out. A row for a symbol
    the recipe does not list, a second row for the same symbol, or a row with
    a key that is not published raises ``ValueError``.
    """
    known = recipe.universe()
    by_symbol: dict[str, dict] = {}
    for row in rows:
        symbol = row.get("symbol")
        if symbol not in known:
            raise ValueError(f"not a symbol of the recipe: {symbol!r}")
        if symbol in by_symbol:
            raise ValueError(f"two rows for {symbol}")
        state = row.get("state")
        expected: tuple[str, ...]
        if state == STATE_READ:
            expected = READ_ROW_KEYS
        elif state == STATE_UNREAD:
            expected = UNREAD_ROW_KEYS
        else:
            raise ValueError(f"{symbol}: unknown row state {state!r}")
        if set(row) != set(expected):
            raise ValueError(f"{symbol}: the row carries keys the snapshot does not publish")
        by_symbol[symbol] = dict(row)
    ordered = [
        by_symbol[symbol] if symbol in by_symbol else unread_row(symbol, REASON_NOT_READ)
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
    }


def is_current_at(snapshot: Mapping, now_ms: int) -> bool:
    """Whether ``snapshot`` is still the current reading at ``now_ms``.

    Through ``fresh_until_ms`` and not after it. A deadline that is not a
    time vouches for nothing.
    """
    until = snapshot.get("fresh_until_ms")
    return isinstance(until, int) and not isinstance(until, bool) and now_ms <= until


def waits_for_next_bar(row: Mapping) -> bool:
    """Whether the side changed and live has not acted on it: one flip per bar.

    True only for a read row whose record holds the other side. A row with
    nothing on record, or anything there that is not a side, waits for nothing.
    """
    if row.get("state") != STATE_READ:
        return False
    side, acted = row.get("side"), row.get("acted_side")
    if not isinstance(side, str) or not isinstance(acted, str):
        return False
    sides = (recipe.LONG, recipe.SHORT)
    return side in sides and acted in sides and acted != side


def entry_state_at(row: Mapping, now_ms: int) -> str | None:
    """Whether the row's flip is an entry at ``now_ms``.

    ``None`` when the row cannot say: an unread row, an entry rule this code
    does not know, a deadline that is not a time. Unreadable is never "open".
    """
    if row.get("state") != STATE_READ:
        return None
    rule_name = row.get("entry_rule")
    if rule_name == ENTRY_RULE_NON_CRYPTO:
        return CLOSE_ONLY_NON_CRYPTO
    if rule_name == ENTRY_RULE_AGE_UNKNOWN:
        return ENTRY_OPEN_AGE_UNKNOWN
    if rule_name != ENTRY_RULE_WINDOW:
        return None
    until = row.get("entry_open_until_ms")
    if isinstance(until, bool) or not isinstance(until, int):
        return None
    return window_state(until, now_ms)

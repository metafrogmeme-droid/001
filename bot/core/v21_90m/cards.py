"""The 90m view's words: the Telegram text, and the lines the card draws.

Everything here renders a snapshot the feed already made or a record the
stats reader already checked. Nothing is fetched and nothing is computed
about the market. The recipe's numbers (how many ATR, how many minutes, the
gate) come from ``recipe.describe_recipe()`` through the snapshot, never
from a sentence here, and the record's figures are printed as the stats file
delivered them.

What no line here does:

* show a side for a pair that was not read;
* call a flip an entry once its window has passed, or on a reading that is
  no longer current;
* name a price, a size, a margin or an order. These are the strategy's
  signals, not an account's trades, and every reply says so and ends on
  :data:`SHADOW_FOOTER`;
* print a record figure for a record that is pending, unreadable or stale,
  or print one window of a record without the other it is shown beside.

The card (``bot/formatters/v21_strategy_card.py``) and the website draw the
same lines from here, so the three surfaces cannot word a state two ways.
"""
from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from bot.core.v21 import recipe as v21_recipe

from . import recipe
from .signal import STATE_FRESH, STATE_HELD, STATE_STALE, STATE_WAITS
from .snapshot import (
    REASON_NOT_READ,
    REASON_READ_FAILED,
    REASON_STALE_DATA,
    STATE_READ,
    row_state_at,
    snapshot_current_at,
)
from .stats import STATUS_PENDING, STATUS_READ, STATUS_STALE, STATUS_UNREADABLE

#: The line under every card, every reply and every web panel of this view.
SHADOW_FOOTER = "Shadow paper results · not financial advice"
#: Said once on every surface: whose signal this is.
NOT_A_TRADE = "This is the strategy's signal, not an account's trade."
#: The banner an admin sees while the view is off for everyone else.
PREVIEW_BANNER = "Admin preview. Not public."
#: The card's badge.
BADGE = "STRATEGY SIGNAL — not a trade call"
#: The card's name for the signal. A bullet, not a middle dot: Orbitron, the
#: card's display face, has no middle dot.
SIGNAL_NAME = "UT BOT \u2022 90M FLIP"

RULE_LINE = "─" * 16
DOORS = ("\U0001f449 <code>/v21 90m</code> the board · <code>/v21 90m &lt;pair&gt;</code> one card "
         "· <code>/v21 90m stats</code> the shadow record · "
         "<code>/v21 90m recipe</code> the rules")
USAGE = ("Use <code>/v21 90m</code>, <code>/v21 90m &lt;pair&gt;</code>, <code>/v21 90m stats</code> "
         "or <code>/v21 90m recipe</code>.")

SIDE_WORD = {recipe.LONG: "LONG", recipe.SHORT: "SHORT"}
_SIDE_BADGE = {recipe.LONG: "\U0001f7e2 LONG", recipe.SHORT: "\U0001f534 SHORT"}
_UNREAD_BADGE = "⚪"
_TREND_WORD = {recipe.LONG: "up", recipe.SHORT: "down"}
_UNREAD_WORDS = {
    REASON_STALE_DATA: "the newest closed 15m candle is missing",
    REASON_NOT_READ: "not read on this close",
    REASON_READ_FAILED: "the candles could not be fetched",
}
_BASIS_WORDS = {"mark_to_market": "mark-to-market", "realized": "realized"}


# --- small readings ---------------------------------------------------------------


def clock_text(ms: int) -> str:
    """``14:15 UTC``."""
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%H:%M UTC")


def day_text(ms: int) -> str:
    """``13 Dec 2026``."""
    at = datetime.fromtimestamp(ms / 1000, UTC)
    return f"{at.day} {at.strftime('%b %Y')}"


def day_clock_text(ms: int) -> str:
    """``13 Dec 14:15 UTC``."""
    at = datetime.fromtimestamp(ms / 1000, UTC)
    return f"{at.day} {at.strftime('%b %H:%M UTC')}"


def span_text(from_ms: int, to_ms: int) -> str:
    """``17 Nov – 10 Dec 2026``; both years when they differ."""
    start = datetime.fromtimestamp(from_ms / 1000, UTC)
    end = datetime.fromtimestamp(to_ms / 1000, UTC)
    head = f"{start.day} {start.strftime('%b')}"
    if start.year != end.year:
        head += f" {start.year}"
    return f"{head} – {end.day} {end.strftime('%b %Y')}"


def pair_text(row: Mapping) -> str:
    """``BTC/USDT``."""
    return f"{row['base']}/{row['symbol'][len(str(row['base'])):]}"


def resolve_symbol(text: str) -> str | None:
    """The pair meant by ``btc``, ``BTC/USDT`` or ``BTCUSDT``; ``None`` for any other word.

    The answer is always one of the recipe's own names, so what a person typed
    never reaches a card. Read the way the 4h view reads it.
    """
    name = text.strip().upper().lstrip("$").split(":")[0].replace("/", "").replace("-", "")
    for candidate in (name, f"{name}USDT"):
        if candidate in recipe.SYMBOLS:
            return candidate
    return None


def unread_reason(row: Mapping) -> str:
    """Why a row was not read, in words, with the class of what went wrong."""
    words = _UNREAD_WORDS.get(str(row.get("reason")), "not read")
    detail = row.get("detail")
    if isinstance(detail, str) and detail:
        words += f" ({html.escape(detail)})"
    return words


def trend_word(row: Mapping) -> str:
    """``up``, ``down`` or ``not read``."""
    return _TREND_WORD.get(str(row.get("trend")), "not read")


def trend_text(row: Mapping) -> str:
    """``4h trend up`` · ``down`` · ``not read``."""
    return f"4h trend {trend_word(row)}"


def multiplier_text(row: Mapping) -> str:
    """``x1.0``, or a dash when the row holds none."""
    value = row.get("trend_multiplier")
    return f"x{value}" if isinstance(value, str) and value else "—"


def multiplier_reason(row: Mapping) -> str:
    """Why the UT Bot's side gets the multiplier it gets."""
    trend = row.get("trend")
    if trend not in _TREND_WORD:
        return "no readable trend, counted as against it"
    return "with the trend" if trend == row.get("ut_side") else "against the trend"


def gate_line(row: Mapping, labels: Mapping) -> tuple[str, bool | None]:
    """The chop gate in words, and whether it passes: ``True``, ``False`` (it holds)
    or ``None`` (too few bars to read the slope, so the gate does not apply)."""
    slope = row.get("slope")
    gate = labels["gate"]
    if not isinstance(slope, str):
        return "Chop gate not read: too few closed 90m bars", None
    if row.get("gate_holds") is True:
        return f"Chop gate holds · slope {slope} < {gate}", False
    return f"Chop gate passed · slope {slope} ≥ {gate}", True


def state_at(row: Mapping, now_ms: int, current: bool) -> str | None:
    """The row's state for a reader at ``now_ms``: a fresh flip on a reading that is
    no longer current is not offered, so it reads as stale. ``None`` when the row
    cannot say."""
    state = row_state_at(row, now_ms)
    if state == STATE_FRESH and not current:
        return STATE_STALE
    return state


def state_chip(row: Mapping, state: str | None, labels: Mapping) -> str:
    """The card's state chip."""
    if state == STATE_FRESH:
        return f"FRESH until {clock_text(row['fresh_until_ms'])}"
    if state == STATE_STALE:
        return "STALE · close-only"
    if state == STATE_HELD:
        return "HELD · chop gate"
    if state == STATE_WAITS:
        return f"WAITS · next {labels['bar']} bar"
    return "NOT READ"


def state_sentence(row: Mapping, state: str | None, labels: Mapping) -> str:
    """One sentence on what the state means for an entry."""
    minutes = labels["entry_minutes"]
    ut = SIDE_WORD.get(str(row.get("ut_side")), "?")
    if state == STATE_FRESH:
        return (f"Entry window open until {clock_text(row['fresh_until_ms'])} "
                f"({minutes} minutes from the first 15m close of this side).")
    if state == STATE_STALE:
        since = row.get("since_ms")
        seen = ""
        if isinstance(since, int) and not isinstance(since, bool):
            seen = f" This side has stood since {day_clock_text(since)} or earlier."
        return f"No entry: a flip older than {minutes} minutes is close-only.{seen}"
    if state == STATE_HELD:
        return (f"The UT Bot reads {ut}. The chop gate holds the flip, so the strategy "
                f"stays {SIDE_WORD.get(str(row.get('side')), '?')}. It is tried again on the "
                "next 15m close.")
    if state == STATE_WAITS:
        return (f"The UT Bot reads {ut}. The strategy already flipped on this "
                f"{labels['bar']} bar, so this change waits for the next one.")
    return "No state on record for this row."


def exits_line(labels: Mapping) -> str:
    """The exits in R, from the recipe's own labels."""
    return (f"Stop {labels['stop_r']} ({labels['stop_atr']} ATR) · take-profit "
            f"{labels['tp1_r']} ({labels['tp_atr']} ATR) on {labels['tp_percent']}% · "
            "the rest closes on the next flip")


def not_current_line(snapshot: Mapping) -> str:
    """The banner of a reading that is no longer the current one."""
    return ("⚠️ <b>Not current.</b> This is the reading of the 15m close on "
            f"{day_clock_text(snapshot['as_of_ms'])}. The closes after it have not been read.")


# --- the shadow record ------------------------------------------------------------


def window_figures(window: Mapping) -> str:
    """``PF <pf> · <return>% · max DD <dd>%`` as delivered; DD left out when absent."""
    ret = str(window["net_return_pct"])
    if not ret.startswith("-"):
        ret = "+" + ret
    parts = [f"PF {window['profit_factor']}", f"{ret}%"]
    if window.get("max_drawdown_pct") is not None:
        parts.append(f"max DD {window['max_drawdown_pct']}%")
    return " · ".join(parts)


def window_facts(window: Mapping) -> str:
    """``n <count> · <span> · <basis>``, and the verdict when there is one."""
    parts = [f"n {window['closed_trades']}", span_text(window["from_ms"], window["to_ms"]),
             _BASIS_WORDS.get(str(window["basis"]), str(window["basis"]))]
    if window.get("verdict") is not None:
        parts.append(f"gate {window['verdict']}")
    return " · ".join(parts)


def record_view(record: Mapping) -> dict:
    """The record as a surface draws it.

    ``heading`` is always present. ``shown`` holds the two windows side by side
    when the record was read, and is empty otherwise: a pending, unreadable or
    stale record carries no figure. ``note`` says why there are none.
    """
    status = record.get("status")
    if status == STATUS_READ:
        by_id = {w["id"]: w for w in record.get("windows", [])}
        shown = [by_id[i] for i in record.get("shown", []) if i in by_id]
        if len(shown) == len(record.get("shown", [])) and len(shown) >= 2:
            return {
                "status": STATUS_READ,
                "heading": f"Shadow record · as of {day_text(record['as_of_ms'])}",
                "sleeve": record.get("sleeve"),
                "shown": [{"label": w["label"], "figures": window_figures(w),
                           "facts": window_facts(w), "source": w["source"]} for w in shown],
                "others": len(by_id) - len(shown),
                "differences": list(record.get("differences", [])),
                "note": None,
            }
        status = STATUS_UNREADABLE
    if status == STATUS_STALE:
        as_of = record.get("as_of_ms")
        when = f" It was made on {day_text(as_of)}" if isinstance(as_of, int) else " It"
        return {"status": STATUS_STALE, "heading": "Shadow record: stale", "sleeve": None,
                "shown": [], "others": 0, "differences": [],
                "note": f"{when.strip()} and is older than seven days, so no figure is shown."}
    if status == STATUS_UNREADABLE:
        return {"status": STATUS_UNREADABLE, "heading": "Shadow record: pending", "sleeve": None,
                "shown": [], "others": 0, "differences": [],
                "note": "The record file could not be read, so no figure is shown."}
    return {"status": STATUS_PENDING, "heading": "Shadow record: pending", "sleeve": None,
            "shown": [], "others": 0, "differences": [],
            "note": "No record has been delivered yet, so no figure is shown."}


def render_record_lines(record: Mapping) -> list[str]:
    """The record as Telegram lines (HTML-escaped)."""
    view = record_view(record)
    lines = [f"<b>{html.escape(view['heading'])}</b>"]
    if not view["shown"]:
        lines.append(html.escape(view["note"]))
        return lines
    if view["sleeve"]:
        lines.append(f"Sleeve: {html.escape(str(view['sleeve']))}")
    for window in view["shown"]:
        lines.append(f"• <b>{html.escape(window['label'])}</b>")
        lines.append(f"  <code>{html.escape(window['figures'])}</code>")
        lines.append(f"  {html.escape(window['facts'])}")
        lines.append(f"  <i>source: {html.escape(window['source'])}</i>")
    if view["others"]:
        lines.append(f"{view['others']} more window(s) on record.")
    if view["differences"]:
        lines.append("How the shadow sleeve differs from live:")
        lines.extend(f"• {html.escape(text)}" for text in view["differences"])
    return lines


# --- the Telegram replies ---------------------------------------------------------


def _head(title: str, preview: bool) -> list[str]:
    lines = []
    if preview:
        lines.append(f"\U0001f512 <b>{PREVIEW_BANNER}</b>")
    lines.append(title)
    return lines


def _tail(record: Mapping | None = None) -> list[str]:
    lines = [RULE_LINE]
    if record is not None:
        lines.append(html.escape(record_view(record)["heading"]) + " · "
                     "<code>/v21 90m stats</code>")
    lines.extend((DOORS, f"<i>{NOT_A_TRADE}</i>", f"<i>{SHADOW_FOOTER}</i>"))
    return lines


def _board_line(row: Mapping, now_ms: int, current: bool, labels: Mapping) -> str:
    name = f"<b>{html.escape(str(row['base']))}</b>"
    if row.get("state") != STATE_READ or row.get("side") not in _SIDE_BADGE:
        return f"{_UNREAD_BADGE} {name} not read: {unread_reason(row)}"
    state = state_at(row, now_ms, current)
    line = f"{_SIDE_BADGE[row['side']]} {name} · "
    if state == STATE_FRESH:
        line += f"fresh until {clock_text(row['fresh_until_ms'])}"
    elif state == STATE_STALE:
        line += "close-only"
    elif state == STATE_HELD:
        line += f"held by the chop gate (UT reads {SIDE_WORD.get(str(row.get('ut_side')), '?')})"
    elif state == STATE_WAITS:
        line += f"waits for the next {labels['bar']} bar"
    else:
        line += "no state on record"
    return line + f" · {trend_text(row)} {multiplier_text(row)}"


def render_board(snapshot: Mapping, now_ms: int, *, preview: bool = False,
                 fault: str | None = None) -> str:
    """Every pair, one line each, the fresh flips first."""
    labels = snapshot["recipe"]["labels"]
    current = snapshot_current_at(snapshot, now_ms)
    lines = _head(f"\U0001f4e1 <b>v2.1 · {labels['bar']}</b> · 15m close "
                  f"{clock_text(snapshot['as_of_ms'])}", preview)
    if not current:
        lines.append(not_current_line(snapshot))
    if fault:
        lines.append(f"⚠️ {html.escape(fault)}.")
    lines.append(RULE_LINE)
    lines.append(f"UT Bot on {labels['bar']} bars, read on every {labels['check']} close. "
                 f"Live from {labels['live_since']}.")
    rows = list(snapshot["rows"])
    fresh = [r for r in rows if state_at(r, now_ms, current) == STATE_FRESH]
    rest = [r for r in rows if r not in fresh]
    lines.extend(_board_line(r, now_ms, current, labels) for r in fresh + rest)
    lines.append(RULE_LINE)
    unread = [str(r["base"]) for r in rows if r.get("state") != STATE_READ]
    counted = f"Read {len(rows) - len(unread)} of {len(rows)}."
    if unread:
        counted += f" Not read: {html.escape(', '.join(unread))}."
    lines.append(counted)
    lines.extend(_tail(snapshot["record"]))
    return "\n".join(lines)


def render_symbol_text(snapshot: Mapping, symbol: str, now_ms: int, *,
                       preview: bool = False) -> str:
    """One pair in full: the card's facts as text."""
    labels = snapshot["recipe"]["labels"]
    row = next(r for r in snapshot["rows"] if r.get("symbol") == symbol)
    current = snapshot_current_at(snapshot, now_ms)
    lines = _head(f"\U0001f4e1 <b>v2.1 · {labels['bar']} · "
                  f"{html.escape(pair_text(row))}</b>", preview)
    if not current:
        lines.append(not_current_line(snapshot))
    lines.append(RULE_LINE)
    if row.get("state") != STATE_READ or row.get("side") not in _SIDE_BADGE:
        lines.append(f"{_UNREAD_BADGE} Not read: {unread_reason(row)}.")
        lines.append("No side is shown for a pair that was not read.")
        lines.extend(_tail())
        return "\n".join(lines)
    state = state_at(row, now_ms, current)
    gate, _ = gate_line(row, labels)
    lines.extend((
        f"- Side: {_SIDE_BADGE[row['side']]} · {state_chip(row, state, labels)}",
        f"- {state_sentence(row, state, labels)}",
        f"- Read: 15m close {clock_text(snapshot['as_of_ms'])}, on {labels['bar']} bars, "
        "the bar still forming included",
        f"- {trend_text(row)} · multiplier <code>{html.escape(multiplier_text(row))}</code> "
        f"({multiplier_reason(row)})",
        f"- {html.escape(gate)}",
        f"- {exits_line(labels)}",
    ))
    lines.extend(_tail(snapshot["record"]))
    return "\n".join(lines)


def card_caption(snapshot: Mapping, symbol: str, now_ms: int, *, preview: bool = False) -> str:
    """The short caption under the card picture."""
    labels = snapshot["recipe"]["labels"]
    row = next(r for r in snapshot["rows"] if r.get("symbol") == symbol)
    lines = _head(f"\U0001f4e1 <b>v2.1 · {labels['bar']} · "
                  f"{html.escape(pair_text(row))}</b> · 15m close "
                  f"{clock_text(snapshot['as_of_ms'])}", preview)
    lines.extend((f"<i>{NOT_A_TRADE}</i>", f"<i>{SHADOW_FOOTER}</i>"))
    return "\n".join(lines)


def render_stats(record: Mapping, *, preview: bool = False) -> str:
    """The shadow record in full."""
    lines = _head("\U0001f4ca <b>v2.1 · 90m · shadow paper record</b>", preview)
    lines.append(RULE_LINE)
    lines.extend(render_record_lines(record))
    lines.extend(_tail())
    return "\n".join(lines)


def render_recipe(facts: Mapping, *, preview: bool = False) -> str:
    """The recipe's own lines."""
    lines = _head(f"\U0001f4dc <b>v2.1 · {facts['labels']['bar']} · the recipe</b>",
                  preview)
    lines.append(RULE_LINE)
    lines.extend(f"• {html.escape(line)}" for line in facts["lines"])
    lines.append(f"Pairs ({len(facts['symbols'])}): {html.escape(', '.join(facts['symbols']))}")
    lines.extend(_tail())
    return "\n".join(lines)


def no_reading_text(*, preview: bool = False) -> str:
    """With no snapshot held."""
    lines = _head("⏳ <b>No 90m reading yet.</b>", preview)
    lines.extend(("One lands after the next 15m close. Try again shortly.",
                  "<code>/v21 90m recipe</code> shows the rules meanwhile.",
                  f"<i>{SHADOW_FOOTER}</i>"))
    return "\n".join(lines)


def previous_recipe_line() -> str:
    """The line above the 4h board while the 90m view is on."""
    labels = recipe.describe_recipe()["labels"]
    before = v21_recipe.describe_recipe()["labels"]["crypto_bar"]
    return (f"<i>Previous recipe ({before}). The live strategy moved to {labels['bar']} on "
            f"{labels['live_since']}. <code>/v21 90m</code> shows it.</i>")


def words_of(arguments: Sequence[str]) -> list[str]:
    """The arguments after ``90m``, blanks dropped."""
    return [word for word in arguments if word.strip()]


#: What ``/v21 90m <word>`` asks for.
ASK_BOARD = "board"
ASK_SYMBOL = "symbol"
ASK_STATS = "stats"
ASK_RECIPE = "recipe"
ASK_USAGE = "usage"


def parse_ask(arguments: Sequence[str]) -> tuple[str, str | None]:
    """``(what, symbol)`` for the words after ``90m``."""
    words = words_of(arguments)
    if not words:
        return ASK_BOARD, None
    if len(words) > 1:
        return ASK_USAGE, None
    word = words[0].strip().lower()
    if word in ("stats", "record"):
        return ASK_STATS, None
    if word in ("recipe", "rules"):
        return ASK_RECIPE, None
    symbol = resolve_symbol(words[0])
    if symbol is None:
        return ASK_USAGE, None
    return ASK_SYMBOL, symbol


def unknown_text(arguments: Sequence[str]) -> str:
    """A word the view does not read."""
    words = words_of(arguments)
    head = ""
    if len(words) == 1:
        head = (f"The 90m view does not read <code>{html.escape(words[0].strip()[:20])}</code>.\n"
                f"It reads: {html.escape(', '.join(recipe.base_asset(s) for s in recipe.SYMBOLS))}.\n")
    return head + USAGE

"""Telegram text drawn from the v2.1 snapshot: the board, one market, a flip.

Everything here is a rendering of rows the feed already made. Nothing is
fetched and nothing is computed about the market. The numbers of the recipe
(how many ATR, how many minutes) are read from ``recipe.describe_recipe()``
when a card is drawn, never written in a sentence here.

Three things a card never does:

* show a side for a row that was not read. The row says why it was not read;
* offer an entry on a reading that is no longer current;
* name a size, a margin or an order. These are signals. ``PLACES_NOTHING`` is
  on every card, with one exception it does not write itself: the board an
  admin draws while v2.1 Open is on ends on the line its caller passes as
  ``footer``, because Open buttons sit under it (``bot/core/v21_open.py``).
"""
from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from bot.formatters.price_text import fmt_price

from . import manual, recipe
from .signal import (
    CLOSE_ONLY_NON_CRYPTO,
    CLOSE_ONLY_STALE_FLIP,
    ENTRY_OPEN,
    ENTRY_OPEN_AGE_UNKNOWN,
)
from .snapshot import (
    REASON_INSUFFICIENT_HISTORY,
    REASON_NO_SIGNAL,
    REASON_NOT_READ,
    REASON_READ_FAILED,
    REASON_STALE_DATA,
    STATE_READ,
    entry_state_at,
    is_current_at,
    waits_for_next_bar,
)

RULE_LINE = "\u2500" * 16
PLACES_NOTHING = "<i>Signals only: no order is placed from this.</i>"
REFERENCE_LEVELS = (
    "<i>Reference levels from the signal's close. Live prices its stop and "
    "take-profit from its own fill and rounds them to the venue's tick.</i>")
DOORS = ("\U0001f449 <code>/v21</code> the board \u00b7 <code>/v21 BTC</code> one market "
         "\u00b7 <code>/v21 recipe</code> the rules \u00b7 <code>/v21 help</code> the manual")
#: What more than one word after ``/v21`` gets.
USAGE = ("Use <code>/v21</code>, <code>/v21 BTC</code>, <code>/v21 recipe</code> or "
         "<code>/v21 help</code>.")

#: A flip alert draws each flip in full up to this many, one line each beyond.
DETAILED_FLIPS = 6
#: Markets a public title names before it gives a count instead.
TITLE_NAMES = 4

_SIDE_BADGE = {recipe.LONG: "\U0001f7e2 LONG", recipe.SHORT: "\U0001f534 SHORT"}
_UNREAD_BADGE = "\u26aa"
_TREND_WORD = {recipe.LONG: "up", recipe.SHORT: "down"}


def trend_word(row: Mapping) -> str:
    """``up``, ``down``, or ``unread`` for a trend nobody could read."""
    trend = row.get("trend")
    return _TREND_WORD.get(trend, "unread") if isinstance(trend, str) else "unread"


def clock_text(ms: int) -> str:
    """``14:15 UTC``."""
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%H:%M UTC")


def day_clock_text(ms: int) -> str:
    """``5 Dec 14:15 UTC``."""
    at = datetime.fromtimestamp(ms / 1000, UTC)
    return f"{at.day} {at.strftime('%b %H:%M UTC')}"


def resolve_symbol(text: str) -> str | None:
    """The recipe symbol meant by ``btc``, ``BTC/USDT`` or ``BTCUSDT``.

    ``None`` for anything the recipe does not read. The answer is always one
    of the recipe's own names, so what a person typed never reaches a card.
    """
    name = text.strip().upper().lstrip("$").split(":")[0].replace("/", "").replace("-", "")
    for candidate in (name, f"{name}USDT"):
        if candidate in recipe.universe():
            return candidate
    return None


def unread_reason(row: Mapping) -> str:
    """Why a row was not read, as a sentence fragment."""
    reason = row.get("reason")
    if reason == REASON_STALE_DATA:
        return "its newest closed candle is missing"
    if reason == REASON_INSUFFICIENT_HISTORY:
        return "not enough history for the signal"
    if reason == REASON_NO_SIGNAL:
        return "the UT Bot has no side on these bars"
    if reason == REASON_READ_FAILED:
        detail = row.get("detail")
        if isinstance(detail, str) and detail:
            return f"the candles could not be read ({html.escape(detail)})"
        return "the candles could not be read"
    if reason == REASON_NOT_READ:
        return "it was not in this reading"
    return "no reason on record"


def not_current_line(snapshot: Mapping) -> str:
    """The banner of a reading that is no longer the current one."""
    return ("\u26a0\ufe0f <b>Not current.</b> This is the reading of the 15m close on "
            f"{day_clock_text(snapshot['as_of_ms'])}. The closes after it have not been read.")


def _board_line(row: Mapping, now_ms: int, current: bool) -> str:
    name = f"<b>{html.escape(str(row['base']))}</b>"
    if row.get("state") != STATE_READ or row.get("side") not in _SIDE_BADGE:
        return f"{_UNREAD_BADGE} {name} not read: {unread_reason(row)}"
    trend = trend_word(row)
    line = (f"{_SIDE_BADGE[row['side']]} {name} <code>{fmt_price(row['close'])}</code>"
            f" \u00b7 trend {trend}")
    if row.get("tier") != recipe.TIER_CRYPTO:
        return line
    line += f" \u00b7 \u00d7{html.escape(str(row['trend_multiplier']))}"
    if waits_for_next_bar(row):
        return line + " \u00b7 waits for the next bar"
    if current and entry_state_at(row, now_ms) == ENTRY_OPEN:
        line += f" \u00b7 entry until {clock_text(row['entry_open_until_ms'])}"
    return line


def render_board(snapshot: Mapping, now_ms: int, *, footer: str = PLACES_NOTHING) -> str:
    """Every symbol of the recipe, one line each, crypto first.

    ``footer`` is the last line: ``PLACES_NOTHING`` unless the caller puts
    Open buttons under the board (``bot/core/v21_open.py``).
    """
    labels = snapshot["recipe"]["labels"]
    current = is_current_at(snapshot, now_ms)
    rows = snapshot["rows"]
    crypto = [r for r in rows if r.get("tier") == recipe.TIER_CRYPTO]
    other = [r for r in rows if r.get("tier") != recipe.TIER_CRYPTO]
    lines = [f"\U0001f4e1 <b>v2.1 SIGNALS</b> \u00b7 15m close {clock_text(snapshot['as_of_ms'])}"]
    if not current:
        lines.append(not_current_line(snapshot))
    lines.append(RULE_LINE)
    if crypto:
        lines.append(f"<b>Crypto</b> \u00b7 {labels['crypto_bar']} bars, read on every "
                     f"{labels['check']} close")
        lines.extend(_board_line(r, now_ms, current) for r in crypto)
    if other:
        lines.append(f"<b>Non-crypto</b> \u00b7 closed {labels['non_crypto_bar']} bars, "
                     "close-only")
        lines.extend(_board_line(r, now_ms, current) for r in other)
    lines.append(RULE_LINE)
    unread = [str(r["base"]) for r in rows if r.get("state") != STATE_READ]
    counted = f"Read {len(rows) - len(unread)} of {len(rows)}."
    if unread:
        counted += f" Not read: {html.escape(', '.join(unread))}."
    lines.extend((counted, DOORS, footer))
    return "\n".join(lines)


def entry_line(row: Mapping, now_ms: int, current: bool, minutes: int) -> str:
    """One market's entry sentence at ``now_ms``.

    ``current`` is whether the reading is still the current one: an open
    window is not offered on a reading that is not. ``minutes`` is the
    recipe's entry window.
    """
    state = entry_state_at(row, now_ms)
    if state == CLOSE_ONLY_NON_CRYPTO:
        return ("- Entry: none. Non-crypto is close-only, so no multiplier, stop or "
                "take-profit applies.")
    if state == ENTRY_OPEN_AGE_UNKNOWN:
        return ("- Entry: the flip could not be dated. Live does not hold an open back for "
                "that.")
    first = row.get("flip_first_close_ms")
    seen = ""
    if isinstance(first, int) and not isinstance(first, bool):
        seen = (f" This side has shown since {day_clock_text(first)}"
                + (" or earlier." if row.get("flip_age_floor") is True else "."))
    if state == CLOSE_ONLY_STALE_FLIP:
        return f"- Entry: closed. A flip older than {minutes} minutes is close-only.{seen}"
    if state == ENTRY_OPEN:
        if not current:
            return "- Entry: not offered on a reading that is not current."
        return (f"- Entry: open until {clock_text(row['entry_open_until_ms'])} "
                f"({minutes} minutes from the first 15m close of this side).")
    return "- Entry: not on record."


def render_symbol_card(snapshot: Mapping, symbol: str, now_ms: int) -> str:
    """One market's row, in full. ``symbol`` is one of the recipe's names."""
    facts = snapshot["recipe"]
    labels = facts["labels"]
    row = next(r for r in snapshot["rows"] if r.get("symbol") == symbol)
    current = is_current_at(snapshot, now_ms)
    crypto = row.get("tier") == recipe.TIER_CRYPTO
    lines = [f"\U0001f4e1 <b>v2.1 \u00b7 {html.escape(str(row['base']))}</b> \u00b7 "
             f"{'crypto' if crypto else 'non-crypto'}"]
    if not current:
        lines.append(not_current_line(snapshot))
    lines.append(RULE_LINE)
    if row.get("state") != STATE_READ or row.get("side") not in _SIDE_BADGE:
        lines.append(f"{_UNREAD_BADGE} Not read: {unread_reason(row)}.")
        lines.append("No side is shown for a market that was not read.")
        lines.extend((RULE_LINE, DOORS, PLACES_NOTHING))
        return "\n".join(lines)

    before = row.get("prev_side")
    side = f"- Side: {_SIDE_BADGE[row['side']]}"
    if before in _SIDE_BADGE:
        side += f" \u00b7 the bar before: {before}"
    bars = (f"{labels['crypto_bar']} bars, the bar still forming included" if crypto
            else f"closed {labels['non_crypto_bar']} bars")
    trend = row.get("trend")
    lines.extend((
        side,
        f"- Read: 15m close {clock_text(snapshot['as_of_ms'])}, on {bars}",
        f"- Signal close: <code>{fmt_price(row['close'])}</code>",
        f"- ATR({facts['signal']['atr_period']}): <code>{fmt_price(row['atr'])}</code> "
        f"(<code>{percent_text(row['atr_pct'])}</code> of the close)",
        f"- UT trail: <code>{fmt_price(row['ut_trail'])}</code>",
    ))
    trend_line = f"- {labels['trend_bar']} trend: {trend_word(row)}"
    if not crypto:
        # Close-only: there is no entry for a multiplier or a level to belong to.
        lines.extend((trend_line, entry_line(row, now_ms, current, 0)))
        lines.extend((RULE_LINE, DOORS, PLACES_NOTHING))
        return "\n".join(lines)
    if trend not in _TREND_WORD:
        factor = "no readable trend, counted as against it"
    elif trend == row["side"]:
        factor = "with the trend"
    else:
        factor = "against the trend"
    lines.extend((
        f"{trend_line} \u00b7 multiplier "
        f"<code>{html.escape(str(row['trend_multiplier']))}</code> ({factor})",
        f"- Stop ref: <code>{fmt_price(row['stop_ref'])}</code> "
        f"({labels['stop_atr']} ATR, on the mark price)",
        f"- Take-profit ref: <code>{fmt_price(row['take_profit_ref'])}</code> "
        f"({labels['tp_atr']} ATR, {labels['tp_percent']}% of the position, post-only)",
        entry_line(row, now_ms, current, facts["stale_flip_max_age_minutes"]),
    ))
    if waits_for_next_bar(row):
        lines.append(
            f"- Acted side: {_SIDE_BADGE[row['acted_side']]}. Live acts on one flip per "
            f"{labels['crypto_bar']} bar: this change waits for the next bar.")
    lines.extend((RULE_LINE, REFERENCE_LEVELS, DOORS, PLACES_NOTHING))
    return "\n".join(lines)


def percent_text(value: object) -> str:
    """``1.79%`` from the row's percent text; a dash when it is not a number."""
    try:
        number = float(str(value))
    except ValueError:
        return "\u2014"
    if number != number:
        return "\u2014"
    return f"{number:.2f}%"


def render_recipe() -> str:
    """The recipe's own lines."""
    facts = recipe.describe_recipe()
    lines = ["\U0001f4dc <b>v2.1 \u00b7 the recipe that runs live</b>", RULE_LINE]
    lines.extend(f"\u2022 {html.escape(line)}" for line in facts["lines"])
    lines.append(RULE_LINE)
    lines.append(f"Crypto ({len(facts['crypto']['symbols'])}): "
                 f"{html.escape(', '.join(facts['crypto']['symbols']))}")
    lines.append(f"Non-crypto ({len(facts['non_crypto']['symbols'])}): "
                 f"{html.escape(', '.join(facts['non_crypto']['symbols']))}")
    lines.extend((RULE_LINE, DOORS, PLACES_NOTHING))
    return "\n".join(lines)


def _words(arguments: Sequence[str]) -> list[str]:
    return [word for word in arguments if word.strip()]


def asks_for_board(arguments: Sequence[str]) -> bool:
    """Whether ``/v21`` with ``arguments`` asks for the board: no word at all."""
    return not _words(arguments)


def v21_reply(
    snapshot: Mapping | None, arguments: Sequence[str], now_ms: int, *, running: bool = True,
    board_footer: str = PLACES_NOTHING,
) -> str:
    """What ``/v21`` answers: the board, one market, the recipe, or a manual text.

    ``snapshot`` is the newest the feed holds, ``None`` when it holds none.
    ``running`` is whether a feed was started where this is answered: with no
    snapshot, "none yet" and "nothing here is reading" are different replies.
    The recipe needs no reading, and neither do the manual (``help``,
    ``manual``) and the signals legend (``signals``, ``legend``) of
    ``manual.py``. A market the recipe does not read is said to be that, with
    the ones it does read. ``board_footer`` is the board's last line
    (``render_board``'s ``footer``); no other reply takes it.
    """
    words = _words(arguments)
    if len(words) > 1:
        return USAGE
    word = words[0].strip().lower() if words else ""
    if word in ("recipe", "rules"):
        return render_recipe()
    if word in manual.WORDS:
        return manual.WORDS[word]
    symbol = None
    if words:
        symbol = resolve_symbol(words[0])
        if symbol is None:
            listed = ", ".join(recipe.base_asset(s) for s in recipe.universe())
            return (f"v2.1 does not read <code>{html.escape(words[0].strip()[:20])}</code>.\n"
                    f"It reads: {html.escape(listed)}.")
    if snapshot is None and not running:
        return ("\u26aa <b>The v2.1 feed is not running here.</b>\n"
                "There is no reading to show, and none is on its way.\n"
                "<code>/v21 recipe</code> shows the rules.")
    if snapshot is None:
        return ("\u23f3 <b>No v2.1 reading yet.</b>\n"
                "The first one lands about a minute after the bot starts, then one follows "
                "every 15m close. Try again shortly.\n"
                "<code>/v21 recipe</code> shows the rules meanwhile.")
    if symbol is not None:
        return render_symbol_card(snapshot, symbol, now_ms)
    return render_board(snapshot, now_ms, footer=board_footer)


def watch_line() -> str:
    """The line ``/watch on`` adds for the flip alerts."""
    labels = recipe.describe_recipe()["labels"]
    return (f"\u2022 v2.1 flips on the {len(recipe.CRYPTO_SYMBOLS)} crypto pairs, one message "
            f"per {labels['check']} close (signals only, <code>/v21</code> for the board)")


def _flip_head(flip: Mapping) -> str:
    row = flip["row"]
    return (f"{_SIDE_BADGE[flip['side']]} <b>{html.escape(str(flip['base']))}</b> "
            f"from {flip['from_side']} \u00b7 <code>{fmt_price(row['close'])}</code>")


def _flip_entry(flip: Mapping, now_ms: int, minutes: int) -> str:
    row = flip["row"]
    state = entry_state_at(row, now_ms)
    if state == ENTRY_OPEN:
        return f"entry until {clock_text(row['entry_open_until_ms'])}"
    if state == CLOSE_ONLY_STALE_FLIP:
        return f"close-only (this side first showed more than {minutes} minutes ago)"
    if state == ENTRY_OPEN_AGE_UNKNOWN:
        return "flip not dated, live does not hold an open back for that"
    return "close-only"


def is_announced(flip: Mapping) -> bool:
    """Whether :func:`flip_alert` announces ``flip``: a crypto market, with
    both of its sides ones a card can draw. Non-crypto is close-only and is
    on the board, not in a message."""
    return (flip.get("tier") == recipe.TIER_CRYPTO
            and flip.get("side") in _SIDE_BADGE and flip.get("from_side") in _SIDE_BADGE)


def flip_alert(flips: Sequence[Mapping], now_ms: int) -> dict | None:
    """One alert for the flips of a reading: ``title``, ``body`` and ``key``.

    ``None`` when there is nothing to announce. Only crypto flips are
    announced: non-crypto is close-only and is on the board. A flip whose
    reading is older than the entry window by the time it is announced is
    named and not drawn, because its levels and its window are no longer news.

    The title goes to a public feed: it names markets and never a side.
    """
    facts = recipe.describe_recipe()
    minutes = facts["stale_flip_max_age_minutes"]
    crypto = [f for f in flips if is_announced(f)]
    if not crypto:
        return None
    limit = now_ms - minutes * recipe.MINUTE_MS
    timely = [f for f in crypto if f["as_of_ms"] >= limit]
    late = [f for f in crypto if f["as_of_ms"] < limit]
    newest = max(f["as_of_ms"] for f in crypto)
    names = [str(f["base"]) for f in crypto]

    lines = [f"\U0001f514 <b>v2.1 FLIP</b> \u00b7 15m close {clock_text(newest)}", RULE_LINE]
    detailed = len(timely) <= DETAILED_FLIPS
    for flip in timely:
        row = flip["row"]
        earlier = "" if flip["as_of_ms"] == newest else f" \u00b7 at {clock_text(flip['as_of_ms'])}"
        entry = _flip_entry(flip, now_ms, minutes)
        factor = f"\u00d7{html.escape(str(row['trend_multiplier']))}"
        if not detailed:
            lines.append(f"{_flip_head(flip)} \u00b7 {factor} \u00b7 {entry}{earlier}")
            continue
        lines.append(f"{_flip_head(flip)}{earlier}")
        lines.append(f"   {facts['labels']['trend_bar']} trend "
                     f"{trend_word(row)} \u00b7 multiplier {factor[1:]}")
        lines.append(f"   Stop ref <code>{fmt_price(row['stop_ref'])}</code> \u00b7 "
                     f"take-profit ref <code>{fmt_price(row['take_profit_ref'])}</code>")
        lines.append(f"   {entry[0].upper()}{entry[1:]}")
    if late:
        told = ", ".join(f"{html.escape(str(f['base']))} to {f['side']} at "
                         f"{clock_text(f['as_of_ms'])}" for f in late)
        lines.append(f"Announced late, read more than {minutes} minutes ago: {told}.")
    lines.append(RULE_LINE)
    if timely:
        lines.append(REFERENCE_LEVELS)
    lines.extend((DOORS, PLACES_NOTHING))
    title = (f"v2.1 flip: {', '.join(names)}" if len(names) <= TITLE_NAMES
             else f"v2.1 flips: {len(names)} markets")
    return {
        "title": title,
        "body": "\n".join(lines),
        "key": f"v21_flip_{newest}_{'-'.join(names)}",
    }

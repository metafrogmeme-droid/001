"""What the two doors show: one card per answer of the desk.

Pure text in, text and buttons out. A card states the desk's verdict
sentence as it was handed over and adds what the result carries; it decides
nothing. Every value that came from outside is escaped, a failure is shown
by its class and venue code only, and no card prints a key.

Margin is in USDT on the admin's own private chat. The Telegram door refuses
to draw a card anywhere else. The website prints the same words as plain
text (`web_text`): it draws no button, because it can confirm nothing.
"""
from __future__ import annotations

import html
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.core.v21 import recipe

from . import book, desk, flags, flow

#: The prefix of every button of this path.
CALLBACK_PREFIX = "v21t:"
_OK, _NO = "ok", "no"

COMMAND = "/v21trade"
OFF_TEXT = "v2.1 admin trading is off on this bot."
ADMIN_ONLY_TEXT = "\U0001f512 v2.1 trading is for allowlisted admins only."
#: What `/v21trade` with no market tells someone who is not an admin: which
#: part is an admin's, and the paper door they do have.
MEMBER_TEXT = (
    "\U0001f512 v2.1 trading on a Bitget key, and its kill switch, are for "
    "allowlisted admins only.\n\n"
    "\U0001f4dd You can open a v2.1 signal on <b>paper</b>: <code>/v21</code> shows "
    "the board with a Paper button on each signal open for entry, and "
    "<code>/v21trade BTC</code> or <code>/v21open BTC</code> draws one card. A "
    "paper open fills your own practice book and nothing reaches an exchange.")
PRIVATE_ONLY_TEXT = "Use /v21trade in a private chat with the bot. It shows your own account."
PLACING_TEXT = ("Your OK arrived. Every check runs again now, and an entry then rests for "
                "up to 20 seconds.\nThis card changes when the outcome is known.")
DISCARDED_TEXT = "Ticket thrown away. Nothing was placed."
#: The last words of a ticket the website asked for, as the website prints it.
OK_IS_IN_TELEGRAM_TEXT = ("The ticket is in your Telegram chat with the bot. Your OK is the tap "
                          "there. This page cannot give it.")

USAGE = (
    "<b>How to use it</b>\n"
    "<code>/v21trade</code> your mode, limits and positions\n"
    "<code>/v21trade BTC</code> draw a ticket from the live v2.1 signal\n"
    "<code>/v21trade close BTC</code> close your own position\n"
    "<code>/v21trade kill</code> stop all opening · <code>/v21trade resume</code>"
)

_MODE_LINES = {
    flags.PAPER: "PAPER. Nothing is sent to Bitget.",
    flags.DEMO: "BITGET DEMO. Demo funds, your own Demo key.",
    flags.LIVE: "LIVE. Real funds on your own Bitget account.",
    flags.BLOCKED: "BLOCKED. The switches disagree, so nothing runs.",
}

_NOTES = {
    "withdraw_scope_unread": ("this key's withdrawal permission could not be read. "
                              "Live refuses a key like that."),
    "no_ip_allowlist": "this key has no IP allowlist. Bind it to this server's IP at Bitget.",
    "flip_age_unknown": ("the age of this flip could not be read, and v2.1 does not hold an "
                         "entry back for that."),
}

_KEEPER = {
    "entry_opened": "your {base} entry was found filled. It is open under its stop.",
    "entry_not_filled": "your {base} entry did not fill. Nothing is open.",
    "entry_given_back": "your {base} entry never reached the venue. Nothing is open.",
    "entry_flattened": ("your {base} entry filled, no stop could be placed, and the fill was "
                        "closed at market."),
    "entry_unprotected": ("your {base} entry filled and has NO stop. This path keeps trying. "
                          "Close it at Bitget now."),
    "stop_resized": "the {base} take-profit filled. The stop now covers {size}.",
    "stop_replaced": "the {base} stop was missing at Bitget and was placed again.",
    "stop_flattened": "the {base} stop could not be placed again, so the rest was closed.",
    "stop_unprotected": "{base} has NO stop. This path keeps trying. Close it at Bitget now.",
    "closed_by_stop": "{base} was stopped out. The position is closed.",
    "closed_flat": "{base} is flat at Bitget. The record is closed and its stop cancelled.",
    "unprotected_opened": "{base} is under a stop again.",
    "unprotected_flattened": "{base} had no stop and was closed at market.",
    "unprotected_unprotected": "{base} still has NO stop. Close it at Bitget now.",
    "closing_closed": "the {base} close went through. The position is closed.",
    "closing_failed": "the {base} close is still not confirmed. It will be tried again.",
    desk.WORD_BOOK_UNREADABLE: ("this path's book could not be read, so your positions are "
                                "not being kept. Their stops stay at Bitget."),
    desk.WORD_KEYS_UNREADABLE: ("your stored Bitget key could not be read, so your positions "
                                "are not being kept. Their stops stay at Bitget."),
    desk.WORD_NOT_ON_ALLOWLIST: ("you are no longer on the admin allowlist, so this path has "
                                 "stopped signing with your key. Your stops stay at Bitget; "
                                 "manage the positions there."),
    desk.WORD_VENUE_SHUT: ("this server is not signing on Bitget's live venue right now, so "
                           "your positions are not being kept. Their stops stay at Bitget; "
                           "manage the positions there."),
}


def _esc(value: Any) -> str:
    return html.escape(str(value))


def _amount(value: Any) -> str:
    """An amount as a person writes it: 11.64, not 11.64000000.

    Only the trailing zeros go. Anything that is not a finite number is shown
    as it came, so an unreadable amount is never drawn as a number.
    """
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return _esc(value)
    return format(number.normalize(), "f") if number.is_finite() else _esc(value)


def ok_data(ticket_id: str) -> str:
    return f"{CALLBACK_PREFIX}{_OK}:{ticket_id}"


def no_data(ticket_id: str) -> str:
    return f"{CALLBACK_PREFIX}{_NO}:{ticket_id}"


def parse_tap(data: Any) -> tuple[bool, str] | None:
    """(is it the OK, the ticket id) of one of this path's buttons; None for anything else."""
    if not isinstance(data, str) or not data.startswith(CALLBACK_PREFIX):
        return None
    action, _, ticket_id = data[len(CALLBACK_PREFIX):].partition(":")
    if action not in (_OK, _NO) or not ticket_id:
        return None
    return action == _OK, ticket_id


def _title(mode: Any) -> str:
    label = str(mode).upper() if mode in _MODE_LINES else "?"
    return f"<b>v2.1 trade · {_esc(label)}</b>"


def _notes(notes: Any) -> list[str]:
    if not isinstance(notes, list):
        return []
    return [f"Note: {_NOTES.get(note, _esc(note))}" for note in notes]


def _lifetime() -> str:
    return f"{desk.TICKET_TTL_MS // 1000} seconds"


def _ticket_lines(result: Mapping) -> tuple[list[str], str]:
    """What a ticket says at either door, and the label of its OK."""
    ticket = result["ticket"]
    base = _esc(ticket.get("base"))
    lines = [_title(ticket.get("mode")), _esc(result["verdict"]), ""]
    if ticket.get("kind") == desk.KIND_CLOSE:
        lines += [
            f"On record: {_esc(ticket.get('size'))} {base}, entered at {_esc(ticket.get('entry'))}",
            "The take-profit comes off first, then a market close, then the stop.",
        ]
        ok_label = "✅ OK, close it"
    else:
        stop_mult, tp_mult = recipe.STOP_ATR_MULT, recipe.TP_ATR_MULT
        lines += [
            f"Entry: post-only limit near {_esc(ticket.get('entry'))}, one attempt",
            f"Size: {_esc(ticket.get('size'))} {base} "
            f"(about {_amount(ticket.get('notional'))} USDT)",
            f"Stop: {_esc(ticket.get('stop'))} on mark price ({stop_mult.normalize()} ATR)",
            f"Take-profit: half at {_esc(ticket.get('take_profit'))} "
            f"({tp_mult.normalize()} ATR)",
            f"Trend multiplier: {_esc(ticket.get('trend_multiplier'))}",
            f"Left today after this: {_esc(ticket.get('margin_left_today'))} USDT margin, "
            f"{_esc(ticket.get('orders_left_today'))} orders",
            "",
            "Prices are indicative. The order is priced again when you tap OK.",
        ]
        ok_label = "✅ OK, place it"
    return lines + _notes(ticket.get("notes")), ok_label


def _ticket_card(result: Mapping) -> tuple[str, list[tuple[str, str]]]:
    lines, ok_label = _ticket_lines(result)
    if result.get("origin") == desk.ORIGIN_WEBSITE:
        lines.append("Asked for on the website. If that was not you, tap Cancel.")
    lines.append(f"This ticket lasts {_lifetime()} and can be used once.")
    ticket_id = str(result["ticket"].get("id"))
    return "\n".join(lines), [(ok_label, ok_data(ticket_id)), ("Cancel", no_data(ticket_id))]


def _entry_outcome(outcome: Mapping, record: Mapping) -> list[str]:
    result, why = outcome.get("result"), _esc(outcome.get("reason") or "no reason on record")
    base, side = _esc(record.get("base")), _esc(str(record.get("side", "")).upper())
    if result == flow.RESULT_OPENED:
        lines = [f"Opened {side} {base}: {_esc(record.get('filled'))} at "
                 f"{_esc(record.get('avg_price'))}.",
                 f"Stop resting at {_esc(record.get('stop_trigger'))} for "
                 f"{_esc(record.get('size'))}."]
        if record.get("tp_price") and not record.get("tp_skip"):
            lines.append(f"Take-profit: {_esc(record.get('tp_qty'))} at "
                         f"{_esc(record.get('tp_price'))}.")
        else:
            lines.append(f"No take-profit ({_esc(record.get('tp_skip') or 'not placed')}). "
                         "The position is open under its stop.")
        return lines
    if result == flow.RESULT_NOT_FILLED:
        return ["The entry did not fill and was cancelled. Nothing is open.",
                "Its margin is back in today's room."]
    if result == flow.RESULT_REFUSED:
        return [f"Bitget refused the entry ({why}). Nothing is open."]
    if result == flow.RESULT_FAILED:
        return [f"The order could not be prepared ({why}). Nothing was sent."]
    if result == flow.RESULT_FLATTENED:
        return [f"The entry filled and its stop could not be placed ({why}),",
                "so the fill was closed at market. Nothing is open."]
    if result == flow.RESULT_UNPROTECTED:
        return [f"The entry filled, its stop could not be placed and the close failed ({why}).",
                f"<b>{base} has NO stop.</b> This path keeps trying. Close it at Bitget now."]
    return [f"The entry's outcome could not be read ({why}).",
            "It stays on the book as sent and holds its margin until it is resolved.",
            f"Look at {COMMAND} in a minute."]


def _close_outcome(outcome: Mapping, record: Mapping) -> list[str]:
    base, side = _esc(record.get("base")), _esc(str(record.get("side", "")).upper())
    if outcome.get("result") == flow.RESULT_CLOSED:
        return [f"Closed {side} {base}: {_esc(outcome.get('qty'))} at market.",
                "Its stop and take-profit are off the venue."]
    return [f"The close is not confirmed ({_esc(outcome.get('reason') or 'no reason on record')}).",
            f"{base} may still be open. It will be tried again; look at {COMMAND}."]


def _position_line(record: Mapping) -> str:
    base, side = _esc(record.get("base")), _esc(str(record.get("side", "")).upper())
    state = record.get("state")
    if state == book.STATE_ENTRY_SENT:
        return f"• {side} {base}: entry sent, outcome not known yet"
    if state == book.STATE_UNPROTECTED:
        return f"• {side} {base} {_esc(record.get('size'))}: <b>NO stop</b>"
    if state == book.STATE_CLOSING:
        return f"• {side} {base} {_esc(record.get('size'))}: closing"
    stop = (f"stop {_esc(record.get('stop_trigger'))}" if record.get("stop_resting")
            else "stop not confirmed")
    return (f"• {side} {base} {_esc(record.get('size'))} at "
            f"{_esc(record.get('avg_price'))}, {stop}")


def _status_lines(result: Mapping) -> list[str]:
    mode = result.get("mode")
    lines = ["<b>v2.1 admin trading</b>",
             f"Mode: {_MODE_LINES.get(str(mode), '?')}"]
    if result.get("mode_reason"):
        lines.append(f"Why: {_esc(result['mode_reason'])}")
    lines.append(f"Kill switch: {'ENGAGED' if result.get('kill') else 'off'}")
    refusal = result.get("opening_refusal")
    lines.append(f"Opening: blocked, {_esc(refusal)}" if refusal else "Opening: allowed")
    caps = result.get("caps")
    if isinstance(caps, dict):
        lines.append(
            f"Limits: {_esc(caps.get('order_margin'))} USDT margin an order "
            f"(cap {_esc(caps.get('max_order_margin'))}), "
            f"{_esc(caps.get('max_daily_margin'))} USDT and "
            f"{_esc(caps.get('max_daily_orders'))} orders a day, "
            f"{_esc(caps.get('leverage'))}x isolated")
    else:
        lines.append(f"Limits: not readable ({_esc(result.get('caps_fault'))})")
    if result.get("book_fault"):
        lines.append(f"Your book: {_esc(result['book_fault'])}. No order is placed until it is.")
    else:
        today = result.get("today") or {}
        lines.append(f"Used today (UTC): {_amount(today.get('margin'))} USDT, "
                     f"{_esc(today.get('orders'))} orders")
        positions = result.get("positions") or []
        lines.append("Your positions:" if positions else "Your positions: none")
        lines += [_position_line(record) for record in positions]
        if result.get("unmanaged"):
            lines.append(f"{_esc(result['unmanaged'])} from another mode are not managed "
                         "in this one.")
    return lines


def _is_status(result: Mapping) -> bool:
    return not any(key in result for key in ("outcome", "discarded", "changed"))


def _kill_card(result: Mapping) -> str:
    if result.get("kill"):
        head = ("Kill switch engaged." if result.get("changed")
                else "The kill switch was already engaged.")
        return (f"\U0001f6d1 {head}\nNo order of this path opens anything. Closing still works, "
                "and stops stay at Bitget.\n<code>/v21trade resume</code> releases it.")
    head = "Kill switch released." if result.get("changed") else "The kill switch was not engaged."
    return f"{head}\nOpening is allowed again, inside the limits."


def render(result: Mapping) -> tuple[str, list[tuple[str, str]]]:
    """The card for one answer of the desk: its text, and its buttons as (label, data)."""
    state = result.get("state")
    if state == desk.STATE_OFF:
        return OFF_TEXT, []
    if state == desk.STATE_NEEDS_OK:
        return _ticket_card(result)
    if state == desk.STATE_BLOCKED:
        return _esc(result.get("verdict")), []
    if "outcome" in result:
        record, outcome = result.get("record") or {}, result.get("outcome") or {}
        lines = (_close_outcome(outcome, record) if result.get("kind") == desk.KIND_CLOSE
                 else _entry_outcome(outcome, record))
        return "\n".join([_title(record.get("mode")), _esc(result.get("verdict")), "", *lines]), []
    if "discarded" in result:
        return DISCARDED_TEXT, []
    if "changed" in result:
        return _kill_card(result), []
    return "\n".join([*_status_lines(result), "", USAGE]), []


_MARKUP = re.compile(r"</?(?:b|code)>")


def plain(card: str) -> str:
    """A card's words without Telegram's markup, for a door that prints text and never HTML.

    The tags go first and the entities are read back after, so a value that
    arrived as ``<b>`` and was escaped comes out as those four characters and
    is never taken for markup.
    """
    return html.unescape(_MARKUP.sub("", card))


def web_text(result: Mapping) -> str:
    """What the website prints for one answer of the desk: the same card as plain text.

    Two differences from the Telegram card, both because the website confirms
    nothing. A ticket says where its OK is and carries no button. A status
    leaves off the Telegram usage lines.
    """
    state = result.get("state")
    if state == desk.STATE_NEEDS_OK:
        lines, _ = _ticket_lines(result)
        return plain("\n".join([*lines, OK_IS_IN_TELEGRAM_TEXT,
                                f"It lasts {_lifetime()} and can be used once."]))
    if state not in (desk.STATE_OFF, desk.STATE_BLOCKED) and _is_status(result):
        return plain("\n".join(_status_lines(result)))
    return plain(render(result)[0])


def keeper_line(event: Mapping) -> str | None:
    """What the keeper tells an admin about one event; None when it is not theirs to hear."""
    word = str(event.get("word") or "")
    record = event.get("record") or {}
    base = record.get("base")
    whose = f"your {_esc(base)} position" if base else "your positions"
    if word in _KEEPER:
        return "v2.1: " + _KEEPER[word].format(base=_esc(base or "a position"),
                                               size=_esc(record.get("size")))
    head, _, detail = word.partition(" ")
    if head == "unread" and detail:
        return (f"v2.1: Bitget could not be read for {whose} ({_esc(detail)}). "
                "It will be tried again.")
    if head == desk.WORD_UNKEPT and detail:
        return (f"v2.1: {whose} could not be kept on this pass ({_esc(detail)}). "
                "Its stop stays at Bitget. It will be tried again.")
    return None

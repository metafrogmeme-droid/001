"""`/signals settings`: the card and its buttons, as pure functions.

A linked member chooses, per signal source, whether its signals reach this
chat (``config/signal_sources.json`` names the sources). The website holds
the switches (``app/lib/signal_prefs.js``); the card is drawn from what the
website answers for this Telegram id, and a tap flips one Telegram switch
there (``PortfolioCommands._signal_settings_tap``). Email is shown and never
switched here: it needs the member's website session and the double
opt-in, so the card links to the Account panel instead.

A button offers the change ("Turn off: v2.1 flips"), the way the pattern
card's "Alerts: off" does, and its data is ``sigp:<source>:<1 on | 0 off>``.
"""

from __future__ import annotations

import html
import re
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

CALLBACK_PREFIX = "sigp:"

#: The one line the bare ``/signals`` card gains.
FOOTER = "Choose which signals reach you here: /signals settings"

UNLINKED = (
    "Link this chat to your RUNECLAW account to choose which signals reach you: "
    "/link. Until then, every signal reaches this chat while /watch is on."
)
UNREADABLE = "Your signal settings could not be read just now. Nothing was changed. Try again in a minute."
NOT_SAVED = "Your choice could not be saved just now. Nothing was changed. Try again in a minute."
NOT_A_SWITCH = "That is not a switch I know. Nothing was changed."
WEB_LABEL = "Email settings on the web"

_EMAIL_STATE = {
    "none": "Email: not confirmed. Switch email on in your account on the website; "
            "we send one confirmation link first.",
    "waiting": "Email: waiting for you to confirm the link we mailed you.",
    "expired": "Email: the confirmation link expired. Ask for a new one in your account on the website.",
    "confirmed": "Email: confirmed.",
}

_TAP = re.compile(r"^sigp:([a-z0-9_]{1,32}):([01])$")


def web_url() -> str:
    from bot.utils.site_url import site_url
    return f"{site_url()}/dashboard#account/asig"


def _on(value: object) -> str:
    return "on" if value is True else "off"


def card(answer: dict) -> str:
    """The settings card for a linked member's answer (HTML)."""
    lines = ["<b>Your signals</b>", "Telegram switches apply while /watch is on.", ""]
    for s in answer["sources"]:
        lines.append(f"• <b>{html.escape(str(s['label']))}</b> — Telegram: {_on(s['telegram'])}"
                     f" · Email: {_on(s['email'])}")
    state = str((answer.get("email") or {}).get("state", ""))
    lines.append("")
    lines.append(html.escape(_EMAIL_STATE.get(state, "Email: its state could not be read.")))
    lines.append("Nothing is placed for you by a signal.")
    return "\n".join(lines)


def keyboard(answer: dict) -> InlineKeyboardMarkup:
    """One button per source offering the change, and the web link for email."""
    rows = []
    for s in answer["sources"]:
        label = html.unescape(str(s["label"]))
        if s["telegram"] is True:
            rows.append([InlineKeyboardButton(f"Turn off: {label}", callback_data=f"{CALLBACK_PREFIX}{s['id']}:0")])
        else:
            rows.append([InlineKeyboardButton(f"Turn on: {label}", callback_data=f"{CALLBACK_PREFIX}{s['id']}:1")])
    rows.append([InlineKeyboardButton(WEB_LABEL, url=web_url())])
    return InlineKeyboardMarkup(rows)


def parse_tap(data: str) -> Optional[tuple[str, bool]]:
    """``(source, telegram on?)`` for a registered source's tap, else None."""
    m = _TAP.match(str(data or ""))
    if not m:
        return None
    from bot.core.signal_registry import load
    if m.group(1) not in {s.id for s in load()}:
        return None
    return m.group(1), m.group(2) == "1"


__all__ = ["CALLBACK_PREFIX", "FOOTER", "UNLINKED", "UNREADABLE", "NOT_SAVED", "NOT_A_SWITCH",
           "card", "keyboard", "parse_tap", "web_url"]

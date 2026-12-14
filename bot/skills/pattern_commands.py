"""/chartpatterns — chart-pattern signals as paper cards. Paper only.

    /chartpatterns              the three newest open signals, a card each
    /chartpatterns <symbol>     only that symbol's pairs
    /chartpatterns all          up to ten open signals, one line each
    /chartpatterns alerts on    a card in this chat when a new signal appears
    /chartpatterns alerts off   (at most five a day; off until a chat says on)
    /chartpatterns help

NOT ``/patterns``: that name was already the operator's learning-store view
(``ScanCommands._cmd_patterns``), and this slice does not move it.

Behind ``PATTERN_SIGNALS_ENABLED`` (``bot/patterns/flag.py``), off by default.
While it is off, everyone is told "Pattern signals are not on yet" and only
an admin (``config.telegram.admin_ids``) sees the cards, under the banner
"Admin preview. Not public.", and no alert is sent to anyone.

PAPER ONLY. A card carries two buttons and no others: "Alerts: on/off" and
"Open on the web". Asking to trade a signal ("/chartpatterns trade", or in words)
is answered "Blocked by your rule: pattern signals are paper only." Nothing
here imports the order path; ``tests/test_pattern_signals_never_reach_the_order_path.py``
walks it.
"""
from __future__ import annotations

import asyncio
import html
import re
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.patterns import alerts, feed, scoreboard, view
from bot.patterns.flag import BANNER, NOT_ON, flag_on
from bot.skills.command_guard import guard
from bot.utils.logger import system_log

DEFAULT_CARDS = 3
ALL_LINES = 10
CALLBACK_PREFIX = "patal:"
WEB_LABEL = "Open on the web"
_TRADE_WORDS = frozenset({"trade", "buy", "sell", "long", "short", "copy", "follow", "execute",
                          "place", "confirm", "take", "enter", "open", "mirror"})
_BASE = re.compile(r"^[A-Z0-9]{2,20}$")

HELP_TEXT = (
    "<b>/chartpatterns</b> — chart-pattern signals, paper only.\n\n"
    "/chartpatterns — the three newest open signals, a card each\n"
    "/chartpatterns &lt;symbol&gt; — only that symbol's pairs\n"
    "/chartpatterns all — up to ten open signals, one line each\n"
    "/chartpatterns alerts on — a card in this chat when a new signal appears, at most five a day\n"
    "/chartpatterns alerts off — stop them\n\n"
    "Levels are R multiples from the entry (E): targets +R, the stop −1.0R. "
    "Nothing here places an order. Strategy-lab test #77 found no pattern that beat "
    "random entries after fees, so this feed is for paper study, not a recommendation."
)


def web_url() -> str:
    from bot.utils.site_url import site_url
    return f"{site_url()}/dashboard#patterns"


def keyboard(alerts_on: Optional[bool]) -> InlineKeyboardMarkup:
    """The card's only buttons. The alerts button offers the change: "Alerts:
    on" when they are off (or unknown), "Alerts: off" when they are on."""
    if alerts_on is True:
        toggle = InlineKeyboardButton("Alerts: off", callback_data=CALLBACK_PREFIX + "off")
    else:
        toggle = InlineKeyboardButton("Alerts: on", callback_data=CALLBACK_PREFIX + "on")
    return InlineKeyboardMarkup([[toggle, InlineKeyboardButton(WEB_LABEL, url=web_url())]])


def card_png(card: Dict[str, Any], layout: str = "A") -> bytes:
    """The card picture, or b"" when it cannot be drawn (the caller then
    sends the plain-text card)."""
    try:
        from bot.formatters.pattern_card import render_pattern_card
        return render_pattern_card(card, layout=layout)
    except Exception as exc:  # noqa: BLE001 - the text card is the fallback
        system_log.warning("pattern card not drawn: %s", type(exc).__name__)
        return b""


def caption_html(card: Dict[str, Any], preview: str = "") -> str:
    return preview + html.escape(view.caption_text(card))


def feed_problem(reading: feed.FeedReading) -> Optional[str]:
    """The sentence for a feed that cannot show cards, or None when it can."""
    if reading.state == feed.ABSENT:
        return "Pattern feed: no signals yet."
    if reading.state == feed.STALE:
        return ("Pattern feed stale: the newest file is more than nine hours old, "
                "so no cards are shown.")
    if reading.state == feed.INVALID:
        return f"Pattern feed unreadable ({reading.reason}), so no cards are shown."
    return None


def scoreboard_line(store: feed.StoreReading) -> str:
    res = store.results
    if res.state == feed.ABSENT:
        return f"Paper scoreboard: {scoreboard.EMPTY_TEXT}"
    if res.state != feed.OK:
        return f"Paper scoreboard: unreadable ({res.reason})"
    board = scoreboard.summarize(res.trades, gate_status=store.feed.gate_status)
    return scoreboard.summary_line(board)


def open_signals(reading: feed.FeedReading, base: Optional[str] = None) -> List[Dict[str, Any]]:
    rows = [s for s in reading.signals if s["status"] == "open"
            and (base is None or s["symbol"].split("/")[0] == base)]
    return sorted(rows, key=lambda s: s["decision_close_ts"], reverse=True)


def one_line(card: Dict[str, Any]) -> str:
    lv = card["levels"]
    return (f"{card['name']} · {card['pair']} · {card['timeframe']} · {card['dir_word']} · "
            f"TP {' / '.join(lv['targets'])} · stop {lv['stop']} · {card['decision_close']}")


def _cards_for(store: feed.StoreReading, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [view.card_view(s, gate_status=store.feed.gate_status, trades=store.results.trades,
                           results_state=store.results.state) for s in rows]


class PatternCommands:
    """The chat surface for the pattern feed."""

    if TYPE_CHECKING:
        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        async def _send_photo(self, update: Update, png: bytes, caption: str,
                              reply_markup=None) -> bool: ...

        def _is_admin(self, update: Update) -> bool: ...

        async def _guard(self, update: Update, command: str, ctx=None) -> bool: ...

    def _pattern_chat_id(self, update: Update) -> str:
        chat = getattr(update, "effective_chat", None)
        return str(getattr(chat, "id", "") or "")

    def _pattern_preview(self, update: Update) -> Optional[str]:
        """"" when the flag is on, the banner for an admin while it is off,
        None for anyone else while it is off."""
        if flag_on():
            return ""
        if self._is_admin(update):
            return BANNER + "\n\n"
        return None

    @guard("scan")
    async def _cmd_chartpatterns(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        args = [a.strip() for a in (getattr(ctx, "args", None) or []) if a.strip()]
        first = args[0].lower() if args else ""
        if first in _TRADE_WORDS:
            await self._send(update, view.TRADE_REFUSAL)
            return
        preview = self._pattern_preview(update)
        if preview is None:
            await self._send(update, NOT_ON)
            return
        if first == "help":
            await self._send(update, preview + HELP_TEXT)
            return
        if first == "alerts":
            await self._patterns_alerts(update, args[1].lower() if len(args) > 1 else "", preview)
            return
        base: Optional[str] = None
        if first and first != "all":
            asked = str(args[0]).upper().split("/")[0]
            if not _BASE.match(asked):
                await self._send(update, preview + "Unknown option. Try /chartpatterns help.")
                return
            base = asked
        store = feed.read_store()
        problem = feed_problem(store.feed)
        if problem is not None:
            await self._send(update, preview + html.escape(problem) + "\n"
                             + html.escape(scoreboard_line(store)))
            return
        rows = open_signals(store.feed, base)
        if not rows:
            where = f" for {base}" if base else ""
            await self._send(update, preview + f"No open pattern signals{where} right now.\n"
                             + html.escape(scoreboard_line(store)))
            return
        alerts_on = alerts.is_on(self._pattern_chat_id(update))
        if first == "all":
            lines = [html.escape(one_line(c)) for c in _cards_for(store, rows[:ALL_LINES])]
            body = "\n".join(f"{i + 1}. {line}" for i, line in enumerate(lines))
            await self._send(update, preview + f"<b>{html.escape(view.BADGE)}</b>\n" + body + "\n\n"
                             + html.escape(scoreboard_line(store)), reply_markup=keyboard(alerts_on))
            return
        for card in _cards_for(store, rows[:DEFAULT_CARDS]):
            caption = caption_html(card, preview)
            png = card_png(card, "A")
            sent = bool(png) and await self._send_photo(update, png, caption, reply_markup=keyboard(alerts_on))
            if not sent:
                await self._send(update, caption, reply_markup=keyboard(alerts_on))
        await self._send(update, preview + html.escape(scoreboard_line(store)))

    async def _patterns_alerts(self, update: Update, choice: str, preview: str) -> None:
        chat_id = self._pattern_chat_id(update)
        if choice not in ("on", "off"):
            state = alerts.is_on(chat_id)
            if state is None:
                await self._send(update, preview + "Pattern alerts: the saved choices could not be read.")
                return
            await self._send(update, preview + f"Pattern alerts are {'on' if state else 'off'} in this chat. "
                             "Use /chartpatterns alerts on or /chartpatterns alerts off.")
            return
        await self._pattern_alerts_set(update, choice == "on", preview)

    async def _pattern_alerts_set(self, update: Update, on: bool, preview: str) -> None:
        chat_id = self._pattern_chat_id(update)
        if not chat_id:
            return
        saved = alerts.set_alerts(chat_id, on, now_ms=feed._now_ms())
        if not saved:
            await self._send(update, preview + "Pattern alerts: the choice could not be saved, "
                             "so nothing changed.")
            return
        if on:
            text = ("Pattern alerts on: a paper card here when a new signal appears, "
                    f"at most {alerts.DAILY_CAP} a day.")
            if not flag_on():
                text += " None are sent while pattern signals are off."
        else:
            text = "Pattern alerts off."
        await self._send(update, preview + text, reply_markup=keyboard(on))

    async def _pattern_alerts_tap(self, update: Update, choice: str) -> None:
        """The "Alerts: on/off" button. Gated on ``scan`` before the dispatcher
        branches (``CALLBACK_PERMISSION``); the flag and admin preview apply."""
        preview = self._pattern_preview(update)
        if preview is None:
            await self._send(update, NOT_ON)
            return
        if choice not in ("on", "off"):
            return
        await self._pattern_alerts_set(update, choice == "on", preview)


Deliver = Callable[[str, Optional[bytes], str, Any], Awaitable[bool]]


async def run_pattern_alerts(deliver: Deliver) -> None:
    """The bot's alert job: one :func:`alerts.alert_pass` every
    ``alerts.POLL_SECONDS``. ``deliver(chat_id, png or None, caption,
    markup)`` answers True when the chat received it. Reads the feed; writes
    only the alert choices file."""

    async def _send(chat_id: str, card: Dict[str, Any]) -> bool:
        png = await asyncio.to_thread(card_png, card, "A")
        return bool(await deliver(chat_id, png or None, caption_html(card), keyboard(True)))

    while True:
        try:
            await alerts.alert_pass(_send)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next pass tries again
            system_log.warning("pattern alert pass failed: %s", type(exc).__name__)
        await asyncio.sleep(alerts.POLL_SECONDS)


__all__ = ["PatternCommands", "run_pattern_alerts", "keyboard", "HELP_TEXT", "WEB_LABEL"]

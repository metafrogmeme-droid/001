"""``/v21trade``: the Telegram door of the admin v2.1 trading path.

Admin only, private chat only, and off unless ``ADMIN_V21_TRADE_ENABLED`` is
set. This file asks the desk (``bot.core.v21_trade.desk``) and draws what it
answers (``bot.core.v21_trade.cards``); it holds no rule of its own. The
desk asks the same admin rule again (a user-store role or
``ADMIN_TELEGRAM_IDS``), so a caller this door let through by mistake is
still refused there.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.core.v21_trade import cards, desk
from bot.skills.command_guard import guard

_KILL_WORDS = ("kill", "stop", "halt")
_RESUME_WORDS = ("resume", "release", "unkill")


def markup_for(buttons: list[tuple[str, str]]) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data) for label, data in buttons]])


def _private(update: Update) -> bool:
    chat = getattr(update, "effective_chat", None)
    return getattr(chat, "type", None) == "private"


def _refusal(update: Update, admin: object) -> str | None:
    """What a caller is told instead of being let through to the desk, or None.

    A group never sees a ticket, a limit or a position, whoever asks there.
    Only a real ``True`` from the handler's admin check admits.
    """
    if not _private(update):
        return cards.PRIVATE_ONLY_TEXT
    return None if admin is True else cards.ADMIN_ONLY_TEXT


class V21TradeCommands:
    """Host contract: ``_send``, ``_is_admin``, ``_get_tg_id`` and ``engine``."""

    if TYPE_CHECKING:
        engine: Any

        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        def _is_admin(self, update: Update) -> bool: ...

        def _get_tg_id(self, update: Update) -> str: ...

    @guard("admin")
    async def _cmd_v21trade(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/v21trade [SYMBOL | close SYMBOL | kill | resume] — admin v2.1 trading.

        Draws a ticket from the live v2.1 signal for the caller's own Bitget
        key; nothing is placed before the caller taps OK on that ticket.
        """
        refusal = _refusal(update, self._is_admin(update))
        if refusal is not None:
            await self._send(update, refusal)
            return
        who = self._get_tg_id(update)
        held = desk.desk_for(self.engine)
        args = [str(a) for a in (ctx.args or [])]
        head = args[0].lower() if args else ""
        if not args or head in ("status", "help"):
            answer = desk.status(held, who)
        elif head in _KILL_WORDS:
            answer = desk.engage_kill(held, who)
        elif head in _RESUME_WORDS:
            answer = desk.release_kill(held, who)
        elif head == "close":
            answer = await desk.propose_close(held, who, args[1] if len(args) > 1 else "")
        else:
            answer = await desk.propose_entry(held, who, args[0])
        text, buttons = cards.render(answer)
        await self._send(update, text, reply_markup=markup_for(buttons))

    async def _v21trade_tap(self, update: Update, data: str) -> None:
        """A tap on a ticket's OK or Cancel. The ticket is the tapper's own or it is refused."""
        refusal = _refusal(update, self._is_admin(update))
        if refusal is not None:
            # Answered beside the card, never over it: the card is its owner's.
            await self._send(update, refusal)
            return
        who = self._get_tg_id(update)
        # A button this path did not draw names no ticket, and the desk says so.
        approved, ticket_id = cards.parse_tap(data) or (True, "")
        held = desk.desk_for(self.engine)
        if not approved:
            text, _ = cards.render(desk.discard(held, who, ticket_id))
            await self._send(update, text, edit=True)
            return
        # The buttons go first: the OK can take twenty seconds to come back.
        await self._send(update, cards.PLACING_TEXT, edit=True)
        text, buttons = cards.render(await desk.confirm(held, who, ticket_id))
        await self._send(update, text, reply_markup=markup_for(buttons), edit=True)

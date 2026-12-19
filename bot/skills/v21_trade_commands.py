"""``/v21trade``: the Telegram door of the admin v2.1 trading path.

The desk is admin only, private chat only, and off unless
``ADMIN_V21_TRADE_ENABLED`` is set. This file asks the desk
(``bot.core.v21_trade.desk``) and draws what it answers
(``bot.core.v21_trade.cards``); it holds no rule of its own. The desk asks
the same admin rule again (a user-store role or ``ADMIN_TELEGRAM_IDS``), so a
caller this door let through by mistake is still refused there.

Someone who is not an admin never reaches the desk: no ticket, no status, no
``close``, and no ``kill`` or ``resume`` (the path's operator controls). What
they are given for ``/v21trade BTC`` is the PAPER card of v2.1 Open
(``V21OpenCommands._v21open_offer``): a practice fill on their own paper
book through the engine's own confirm, behind that door's own flag. It reads
no Bitget key and no ticket of this path.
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
    """Host contract: ``_send``, ``_is_admin``, ``_get_tg_id``, ``engine`` and
    ``_v21open_offer`` (the paper card a caller who is not an admin is given)."""

    if TYPE_CHECKING:
        engine: Any

        async def _v21open_offer(self, update: Update, market: str
                                 ) -> tuple[str, Any]: ...

        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        def _is_admin(self, update: Update) -> bool: ...

        def _get_tg_id(self, update: Update) -> str: ...

    @guard("trade")
    async def _cmd_v21trade(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/v21trade [SYMBOL | close SYMBOL | kill | resume] — admin v2.1 trading.

        For an admin: draws a ticket from the live v2.1 signal for the
        caller's own Bitget key; nothing is placed before the caller taps OK
        on that ticket. For anyone else who may trade: ``/v21trade SYMBOL``
        draws the PAPER card of v2.1 Open, and every other word of this
        command stays an admin's.
        """
        if not _private(update):
            await self._send(update, cards.PRIVATE_ONLY_TEXT)
            return
        args = [str(a) for a in (ctx.args or [])]
        head = args[0].lower() if args else ""
        # Only a real ``True`` from the admin check reaches the desk.
        if self._is_admin(update) is not True:
            await self._v21trade_member(update, args, head)
            return
        who = self._get_tg_id(update)
        held = desk.desk_for(self.engine)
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

    async def _v21trade_member(self, update: Update, args: list[str], head: str) -> None:
        """What ``/v21trade`` answers someone who is not an admin.

        The desk is never asked. The kill switch, its release and ``close``
        are refused as an admin's. A market draws the PAPER card of v2.1 Open
        (its own flag and rules decide, and it can only be a practice fill
        for this caller). With no market, the two doors are named.
        """
        if head in _KILL_WORDS or head in _RESUME_WORDS or head == "close":
            await self._send(update, cards.ADMIN_ONLY_TEXT)
            return
        if not args or head in ("status", "help"):
            await self._send(update, cards.MEMBER_TEXT)
            return
        text, markup = await self._v21open_offer(update, args[0])
        await self._send(update, text, reply_markup=markup)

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

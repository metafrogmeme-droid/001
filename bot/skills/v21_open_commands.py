"""``/v21open`` and the v2.1 board's Open buttons: the Telegram door of
``bot/core/v21_open.py``.

Off unless ``V21_OPEN_ENABLED`` is set; admin only and private chat only.
Everyone else keeps the signals-only board, unchanged. This file draws what
the rules answer and holds no rule of its own. The order is placed, or
refused, by ``engine.confirm_trade``, the call the existing Confirm button
makes, with the admin's own Telegram id and the card's mode.
"""
from __future__ import annotations

import html
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.core import v21_open
from bot.core.v21 import cards as v21_cards
from bot.core.v21 import feed as v21_feed
from bot.skills.command_guard import guard

#: Open buttons on one keyboard row.
_PER_ROW = 3


def _private(update: Update) -> bool:
    chat = getattr(update, "effective_chat", None)
    return getattr(chat, "type", None) == "private"


def _markup(rows: list[list[tuple[str, str]]]) -> Optional[InlineKeyboardMarkup]:
    rows = [row for row in rows if row]
    if not rows:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data) for label, data in row]
         for row in rows])


def _card_markup(card: v21_open.Card) -> Optional[InlineKeyboardMarkup]:
    return _markup([[("✅ Confirm", v21_open.confirm_data(card.id)),
                     ("Cancel", v21_open.cancel_data(card.id))]])


def _refusal(update: Update, admin: object) -> Optional[str]:
    """What a caller is told instead of a card, or None to go on.

    The flag, then a private chat, then the admin check. Only a real ``True``
    from the handler's admin check admits.
    """
    if not v21_open.flag_on():
        return v21_open.OFF_TEXT
    if not _private(update):
        return v21_open.PRIVATE_ONLY_TEXT
    if admin is not True:
        return v21_open.ADMIN_ONLY_TEXT
    return None


class V21OpenCommands:
    """Host contract: ``_send``, ``_is_admin``, ``_get_tg_id``, ``_can_trade_live``
    and ``engine``."""

    if TYPE_CHECKING:
        engine: Any

        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        def _is_admin(self, update: Update) -> bool: ...

        def _get_tg_id(self, update: Update) -> str: ...

        def _can_trade_live(self, tg_id) -> bool: ...

    async def _v21_board_extras(self, update: Update, snapshot: Optional[dict],
                                now_ms: int) -> tuple[str, Optional[InlineKeyboardMarkup]]:
        """The board's last line and keyboard for this caller.

        Everyone but an admin in a private chat with the flag on gets the
        signals-only line and no buttons. An admin gets an Open button on
        each row v2.1 would enter now that Bitget lists; with none, a line
        that says so rather than "Tap Open". While a confirm would place
        nothing for them (neither live nor paper, or live without the live
        permission) the line says that, and there is no button.
        """
        if snapshot is None or _refusal(update, self._is_admin(update)) is not None:
            return v21_cards.PLACES_NOTHING, None
        # A tap that every card would refuse is no button: say why instead.
        who = self._get_tg_id(update)
        mode = v21_open.mode_for(self.engine, who)
        if mode is None:
            return v21_open.NEITHER_TEXT, None
        if mode == "LIVE" and self._can_trade_live(who) is not True:
            return v21_open.LIVE_NOT_PERMITTED_TEXT, None
        buttons: list[tuple[str, str]] = []
        for row in snapshot.get("rows") or ():
            if v21_open.entry_refusal(snapshot, row, now_ms) is not None:
                continue
            if await v21_open.listing(self.engine, v21_open.pair_of(row)) is not True:
                continue
            buttons.append((f"Open {row['base']} {str(row['side']).upper()}",
                            v21_open.open_data(row["base"])))
        if not buttons:
            return v21_open.NO_ENTRY_FOOTER, None
        rows = [buttons[i:i + _PER_ROW] for i in range(0, len(buttons), _PER_ROW)]
        return v21_open.ADMIN_FOOTER, _markup(rows)

    @guard("admin")
    async def _cmd_v21open(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/v21open SYMBOL — draw a card to open one v2.1 signal (admin).

        Nothing is placed before the caller taps Confirm on that card.
        """
        refusal = _refusal(update, self._is_admin(update))
        if refusal is not None:
            await self._send(update, refusal)
            return
        args = [str(a) for a in (ctx.args or [])]
        if not args:
            await self._send(update, v21_open.USAGE_TEXT)
            return
        text, markup = await self._v21open_draw(update, args[0])
        await self._send(update, text, reply_markup=markup)

    async def _v21open_draw(self, update: Update, market: str,
                            note: Optional[str] = None
                            ) -> tuple[str, Optional[InlineKeyboardMarkup]]:
        """A card for ``market``, or the reason there is none."""
        who = self._get_tg_id(update)
        snapshot = v21_feed.held_snapshot(self.engine)
        now_ms = v21_feed.wall_clock_ms()
        if snapshot is None:
            # No reading is not "no such market": the two are told apart.
            return v21_open.NO_READING_TEXT, None
        row = v21_open.find_row(snapshot, market)
        if row is None:
            name = html.escape(str(market).upper()[:20])
            return v21_open.blocked(f"{name} is not a v2.1 market."), None
        why = v21_open.entry_refusal(snapshot, row, now_ms)
        if why is not None:
            return v21_open.blocked(why), None
        pair = v21_open.pair_of(row)
        listed = await v21_open.listing(self.engine, pair)
        if listed is None:
            return v21_open.blocked(f"whether Bitget lists {row['base']} on USDT-FUTURES "
                                    "could not be read."), None
        if listed is False:
            return v21_open.blocked(f"{row['base']} is not listed on Bitget "
                                    "USDT-FUTURES."), None
        mode = v21_open.mode_for(self.engine, who)
        if mode is None:
            return v21_open.NEITHER_TEXT, None
        if mode == "LIVE" and self._can_trade_live(who) is not True:
            return v21_open.LIVE_NOT_PERMITTED_TEXT, None
        price = await v21_open.price_of(self.engine, pair)
        if price is None:
            return v21_open.blocked(f"{row['base']}'s price could not be read."), None
        try:
            card = v21_open.draw(row, who, price, mode)
        except ValueError:
            return v21_open.blocked(f"{row['base']}'s levels could not be drawn: "
                                    "its ATR or trend multiplier cannot be used."), None
        v21_open.book_for(self.engine).put(card)
        return v21_open.card_text(card, note), _card_markup(card)

    async def _v21open_tap(self, update: Update, data: str) -> None:
        """A tap on Open, Confirm or Cancel."""
        refusal = _refusal(update, self._is_admin(update))
        if refusal is not None:
            # Answered beside the card, never over it: the card is its owner's.
            await self._send(update, refusal)
            return
        tap = v21_open.parse_tap(data)
        if tap is None:
            await self._send(update, v21_open.GONE_TEXT)
            return
        kind, arg = tap
        if kind == "open":
            # Beside the board: the board stays as it was.
            text, markup = await self._v21open_draw(update, arg)
            await self._send(update, text, reply_markup=markup)
        elif kind == "cancel":
            if v21_open.book_for(self.engine).discard(self._get_tg_id(update), arg):
                await self._send(update, v21_open.CANCELLED_TEXT, edit=True)
            else:
                await self._send(update, v21_open.GONE_TEXT)
        else:
            await self._v21open_confirm(update, arg)

    async def _v21open_confirm(self, update: Update, card_id: str) -> None:
        who = self._get_tg_id(update)
        taken = v21_open.book_for(self.engine).take(who, card_id)
        if taken.card is None:
            if taken.why == v21_open.EXPIRED:
                await self._send(update, v21_open.EXPIRED_TEXT, edit=True)
            else:
                # Beside: the message may already hold this card's outcome.
                await self._send(update, v21_open.GONE_TEXT)
            return
        card = taken.card
        # The buttons go first: the confirm can take a while to come back.
        await self._send(update, v21_open.PLACING_TEXT, edit=True)
        snapshot = v21_feed.held_snapshot(self.engine)
        now_ms = v21_feed.wall_clock_ms()
        if snapshot is None:
            await self._send(update, v21_open.NO_READING_TEXT, edit=True)
            return
        row = v21_open.find_row(snapshot, card.base)
        if row is None:
            await self._send(update, v21_open.blocked(
                f"{card.base} is not on the v2.1 reading now."), edit=True)
            return
        why = v21_open.entry_refusal(snapshot, row, now_ms)
        if why is None and row.get("side") != card.side:
            why = (f"the signal changed since the card was drawn: {card.base} is "
                   f"{str(row.get('side')).upper()} now.")
        if why is not None:
            await self._send(update, v21_open.blocked(why), edit=True)
            return
        text, markup = await self._v21open_requote(update, card, row)
        if text is not None:
            await self._send(update, text, reply_markup=markup, edit=True)
            return
        await self._v21open_place(update, card)

    async def _v21open_requote(self, update: Update, card: v21_open.Card, row: Mapping
                               ) -> tuple[Optional[str], Optional[InlineKeyboardMarkup]]:
        """A new card when anything the card bound reads differently now, or
        a refusal when it cannot be read; (None, None) to place this one."""
        pair = v21_open.pair_of(row)
        if await v21_open.listing(self.engine, pair) is not True:
            return v21_open.blocked(f"{card.base} is not listed on Bitget USDT-FUTURES, "
                                    "or the listing could not be read."), None
        mode = v21_open.mode_for(self.engine, card.owner)
        if mode is None:
            return v21_open.NEITHER_TEXT, None
        price = await v21_open.price_of(self.engine, pair)
        if price is None:
            return v21_open.blocked(f"{card.base}'s price could not be read."), None
        why = v21_open.requote_reason(card, price, mode)
        if why is None and row.get("bar_ts") != card.bar_ts:
            why = "a new 4h bar closed since the last card."
        if why is None:
            return None, None
        return await self._v21open_draw(update, card.base, note=why)

    async def _v21open_place(self, update: Update, card: v21_open.Card) -> None:
        """Hand the card's idea to the engine's own confirm, once."""
        if card.mode == "LIVE" and self._can_trade_live(card.owner) is not True:
            # H-18, the per-user live permission, asked again at the moment of
            # placing: a revoke between the draw and the tap is honoured.
            await self._send(update, v21_open.LIVE_NOT_PERMITTED_TEXT, edit=True)
            return
        idea_id = v21_open.stage(self.engine, card)
        try:
            result = await self.engine.confirm_trade(
                idea_id, user_id=card.owner, expect_live=card.mode == "LIVE")
        except Exception as exc:
            v21_open.withdraw(self.engine, idea_id)
            v21_open.record_open(card, None, raised=exc)
            # The class, never the message: an exception's text can carry
            # what the venue was sent. Whether anything landed is unknown.
            await self._send(update, (
                f"⚠️ The confirm failed ({type(exc).__name__}). Check "
                "<code>/positions</code> before you tap Open again."), edit=True)
            return
        # Every outcome, an unverified one included (see `withdraw`).
        v21_open.withdraw(self.engine, idea_id)
        v21_open.record_open(card, result)
        await self._send(update, v21_open.outcome_text(result), edit=True)

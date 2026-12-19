"""``/v21open`` and the v2.1 board's Open buttons: the Telegram door of
``bot/core/v21_open.py``.

Off unless ``V21_OPEN_ENABLED`` is set, and private chat only. Whoever may
trade (the ``trade`` permission, held by ``paper`` and ``trader``) gets PAPER
cards: a practice fill on their own paper book. A LIVE card is an admin's who
holds the live permission, and nobody else's (``v21_open.card_refusal``,
asked at the board, at the draw and again at the moment of placing). A
viewer keeps the signals-only board. This file draws what the rules answer
and holds no rule of its own. The order is placed, or refused, by
``engine.confirm_trade``, the call the existing Confirm button makes, with
the caller's own Telegram id and the card's mode, so a PAPER card can never
place a live order: the engine refuses a confirm that would land in the
other mode.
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
#: Paper buttons on one row: the label carries the mode, so it is longer.
_PER_ROW_PAPER = 2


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


def _refusal(update: Update) -> Optional[str]:
    """What a caller is told instead of a card, or None to go on.

    The flag, then a private chat. WHO may have which card is not asked here:
    it depends on the mode, so it is ``_card_refusal``'s, asked wherever a
    mode is read.
    """
    if not v21_open.flag_on():
        return v21_open.OFF_TEXT
    if not _private(update):
        return v21_open.PRIVATE_ONLY_TEXT
    return None


class V21OpenCommands:
    """Host contract: ``_send``, ``_is_admin``, ``_get_tg_id``, ``_can_trade_live``,
    ``users`` and ``engine``."""

    if TYPE_CHECKING:
        engine: Any
        users: Any

        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        def _is_admin(self, update: Update) -> bool: ...

        def _get_tg_id(self, update: Update) -> str: ...

        def _can_trade_live(self, tg_id) -> bool: ...

    def _v21open_card_refusal(self, update: Update, mode: Optional[str]) -> Optional[str]:
        """Why this caller gets no card of ``mode``, or None.

        ``v21_open.card_refusal`` over this handler's own readings: PAPER for
        anyone the door admitted, LIVE for an admin who holds the live
        permission (H-18, `_can_trade_live`) and for nobody else. The live
        permission is read only for a LIVE card, so a paper card asks nothing
        about live trading.
        """
        may_live = (self._can_trade_live(self._get_tg_id(update))
                    if mode == "LIVE" else None)
        return v21_open.card_refusal(mode, admin=self._is_admin(update),
                                     may_trade_live=may_live)

    def _v21open_may_trade(self, update: Update) -> bool:
        """Whether the caller holds ``trade``, the permission a tap on Open
        and ``/v21open`` are gated by. The board is a ``scan`` command, so a
        viewer reads it: a button there would be one their role cannot press.
        Only a real ``True`` counts."""
        try:
            return self.users.has_permission(self._get_tg_id(update), "trade") is True
        except Exception:
            return False

    async def _v21_board_extras(self, update: Update, snapshot: Optional[dict],
                                now_ms: int) -> tuple[str, Optional[InlineKeyboardMarkup]]:
        """The board's last line and keyboard for this caller.

        With the flag off, in a group, or for a caller who may not trade (a
        viewer) it is the signals-only line and no buttons. Anyone else gets
        a button on each row v2.1 would enter now that Bitget lists, and the
        button says which mode it opens in: "Paper" for a practice fill on
        the caller's own paper book, "Open" for a LIVE order, which only an
        admin holding the live permission is ever offered. With no row to
        enter, a line that says so rather than "Tap Open". While a confirm
        would place nothing for them (neither live nor paper, live without
        the live permission, or live for someone who is not an admin) the
        line says that, and there is no button.
        """
        if (snapshot is None or _refusal(update) is not None
                or not self._v21open_may_trade(update)):
            return v21_cards.PLACES_NOTHING, None
        # A tap that every card would refuse is no button: say why instead.
        who = self._get_tg_id(update)
        mode = v21_open.mode_for(self.engine, who)
        why = self._v21open_card_refusal(update, mode)
        if why is not None or mode is None:
            return why or v21_open.NEITHER_TEXT, None
        buttons: list[tuple[str, str]] = []
        for row in snapshot.get("rows") or ():
            if v21_open.entry_refusal(snapshot, row, now_ms) is not None:
                continue
            if await v21_open.listing(self.engine, v21_open.pair_of(row)) is not True:
                continue
            buttons.append((v21_open.open_label(row, mode),
                            v21_open.open_data(row["base"])))
        if not buttons:
            return v21_open.NO_ENTRY_FOOTER, None
        per_row = _PER_ROW if mode == "LIVE" else _PER_ROW_PAPER
        rows = [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]
        return v21_open.board_footer(mode), _markup(rows)

    @guard("trade")
    async def _cmd_v21open(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/v21open SYMBOL — draw a card to open one v2.1 signal.

        A PAPER card for anyone who may trade; a LIVE card only for an admin
        who holds the live permission (`_v21open_card_refusal`, which asks
        `_is_admin`). Nothing is placed before the caller taps Confirm on
        that card.
        """
        args = [str(a) for a in (ctx.args or [])]
        refusal = _refusal(update)
        if refusal is None and not args:
            refusal = v21_open.USAGE_TEXT
        if refusal is not None:
            await self._send(update, refusal)
            return
        text, markup = await self._v21open_offer(update, args[0])
        await self._send(update, text, reply_markup=markup)

    async def _v21open_offer(self, update: Update, market: str
                             ) -> tuple[str, Optional[InlineKeyboardMarkup]]:
        """A card for ``market`` behind this door's own flag and private-chat
        rule, or what the caller is told instead. ``/v21open`` and a
        ``/v21trade SYMBOL`` from someone who is not an admin both draw
        through here, so the second cannot skip what the first asks."""
        refusal = _refusal(update)
        if refusal is not None:
            return refusal, None
        return await self._v21open_draw(update, market)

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
        refused = self._v21open_card_refusal(update, mode)
        if refused is not None or mode is None:
            return refused or v21_open.NEITHER_TEXT, None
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
        refusal = _refusal(update)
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

    # The mode read below is the card owner's, and the owner is the presser:
    # `CardBook.take` hands a card only to the id that drew it.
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
        # Who may have a card of this mode, asked again at the moment of
        # placing: a LIVE card needs an admin (`_is_admin`) AND H-18, the
        # per-user live permission (`_can_trade_live`), so a role or a grant
        # revoked between the draw and the tap is honoured. A PAPER card asks
        # neither, and the engine below refuses it if the confirm would be
        # live (`expect_live=False`).
        may_live = self._can_trade_live(card.owner) if card.mode == "LIVE" else None
        refused = v21_open.card_refusal(card.mode, admin=self._is_admin(update),
                                        may_trade_live=may_live)
        if refused is not None:
            await self._send(update, refused, edit=True)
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

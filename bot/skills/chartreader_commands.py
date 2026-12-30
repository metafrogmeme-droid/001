"""ChartReader beta on Telegram: send a chart picture, get back a pattern
name, a confidence and one line of reason. Experimental, hidden, off by
default (``docs/chartreader-beta.md``).

There is no command to type. While ``CHARTREADER_BETA`` is on, a photo or an
image document is claimed when all of these hold:

* the sender is in the beta (``CHARTREADER_BETA_USERS``, or everyone when
  that is unset);
* it was sent in a private chat, or its caption is ``/chartreader`` (so the
  bot does not answer every picture posted in a group);
* it is not an admin's captioned question. A photo an admin sends with a
  caption is still the operator's vision chat (``_handle_photo``), unless the
  caption is ``/chartreader``.

``/chartreader BTC/USDT 4h`` as a caption passes the symbol and the timeframe
to the backend as hints.

While the flag is off no handler is registered (``_chartreader_handlers``
returns none), so a change of the flag takes a restart to reach Telegram.

READ ONLY. The mixin asks its handler for ``_send`` and ``_is_admin_id`` and
nothing else: not the engine, not the registry, not the user store.
``tests/test_chartreader_places_nothing.py`` holds that.
"""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Callable, List, Optional, Tuple

from telegram import Message, Update
from telegram.ext import ContextTypes, MessageHandler, filters

from bot.chartreader import reader, settings

log = logging.getLogger("runeclaw.chartreader")

_COMMAND = re.compile(r"/chartreader(?:@\w+)?(?:\s+(.*))?", re.ASCII | re.DOTALL)


def caption_words(caption: Optional[str]) -> Optional[List[str]]:
    """The words after ``/chartreader``, or None when the caption is not that command."""
    match = _COMMAND.fullmatch((caption or "").strip())
    return None if match is None else (match.group(1) or "").split()


def hints(words: List[str]) -> Tuple[str, str]:
    """``(timeframe, symbol)`` from the caption's words, each ``""`` when absent."""
    timeframe = symbol = ""
    for word in words:
        if not timeframe and reader.timeframe_hint(word):
            timeframe = word
        elif not symbol and reader.symbol_hint(word):
            symbol = word
    return timeframe, symbol


def _claim_filter(claims: Callable[[Message], bool]) -> filters.MessageFilter:
    class Claims(filters.MessageFilter):
        def filter(self, message: Message) -> bool:
            return claims(message)

    return Claims(name="ChartReaderClaims")


class ChartReaderCommands:
    """The chat surface of the ChartReader beta."""

    if TYPE_CHECKING:
        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        def _is_admin_id(self, tg_id: str) -> bool: ...

    def _chartreader_handlers(self) -> list:
        """The handlers to register: one while the flag is on, none while it is off."""
        if not settings.flag_on():
            return []
        pictures = filters.PHOTO | filters.Document.IMAGE
        return [MessageHandler(pictures & _claim_filter(self._chartreader_claims), self._handle_chart_image)]

    def _chartreader_claims(self, message: Message) -> bool:
        """Whether this picture is the ChartReader's. See the module docstring."""
        if not settings.flag_on():
            return False
        sender = getattr(message, "from_user", None)
        if sender is None:
            return False
        user = str(sender.id)
        if not settings.in_beta(user):
            return False
        if caption_words(message.caption) is not None:
            return True
        if getattr(message.chat, "type", "") != "private":
            return False
        return not (message.caption and self._is_admin_id(user))

    async def _handle_chart_image(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if message is None or not self._chartreader_claims(message):
            return
        tg_file = message.photo[-1] if message.photo else message.document
        if tg_file is None or message.from_user is None:
            return
        user = str(message.from_user.id)
        timeframe, symbol = hints(caption_words(message.caption) or [])
        early = reader.precheck(user, declared_size=getattr(tg_file, "file_size", None))
        if early is not None:
            await self._send(update, early.html())
            return
        try:
            remote = await tg_file.get_file()
            raw = bytes(await remote.download_as_bytearray())
        except Exception as exc:  # noqa: BLE001 - the class is logged; the message may hold the bot token
            log.warning("chartreader download failed: %s", type(exc).__name__)
            await self._send(update, reader.download_failed().html())
            return
        reading = await reader.read_chart(user, raw, timeframe=timeframe, symbol=symbol)
        await self._send(update, reading.html())

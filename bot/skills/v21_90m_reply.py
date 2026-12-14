"""What ``/v21 90m`` answers: the 90m board, one pair's card, the record, the rules.

A module-level leaf, so a test drives the reply without a Telegram update:
``ScanCommands._v21_ninety_reply`` decides who may see the view (the flag,
or an admin while it is off) and sends what this returns. Nothing here
decides who is an admin, and nothing here sends.

Where the reading comes from:

* with the view on, the feed task the monitor started holds it. The reply
  reads what is held and asks the market for nothing;
* with the view off, no feed task runs. An admin's preview reads once per
  15m close on demand (``refresh_feed90``, which reads only the pairs not yet
  read for that close), holds it on the engine, and starts no task and
  pushes nothing to the website.

Every reply is text a person reads. No reply carries a keyboard: the view has
no control of any kind, so there is nothing to tap.
"""
from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from bot.core.v21_90m import cards, feed
from bot.core.v21_90m.recipe import describe_recipe
from bot.core.v21_90m.stats import read_record
from bot.formatters.v21_strategy_card import card_data, render_v21_card

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NinetyReply:
    """``text`` always; ``png`` and ``caption`` when a card was drawn."""

    text: str
    png: bytes = b""
    caption: str = ""


async def _reading(engine: Any, preview: bool, now_ms: int) -> tuple[dict | None, str | None]:
    """The snapshot to draw and the feed's fault, if any."""
    held = feed.held_feed90(engine)
    if held is not None and held.started_ms is not None:
        return held.snapshot, feed.feed90_fault(held, now_ms)
    if not preview:
        # The view is on and no feed runs here: say there is no reading, fetch nothing.
        return (held.snapshot if held is not None else None), None
    getter = getattr(engine, "get_futures_exchange", None)
    if not callable(getter):
        return None, None
    snapshot = await feed.refresh_feed90(feed.feed90_state(engine), getter, now_ms=now_ms)
    return snapshot, None


async def v21_90m_reply(engine: Any, arguments: Sequence[str], *, preview: bool,
                        now_ms: int | None = None) -> NinetyReply:
    """The reply to ``/v21 90m`` + ``arguments`` for a caller allowed to see the view.

    ``preview`` is True for an admin while the view is off for everyone else:
    every reply then opens on the preview banner.
    """
    now = feed.wall_clock_ms() if now_ms is None else now_ms
    ask, symbol = cards.parse_ask(arguments)
    if ask == cards.ASK_USAGE:
        return NinetyReply(cards.unknown_text(arguments))
    if ask == cards.ASK_RECIPE:
        return NinetyReply(cards.render_recipe(describe_recipe(), preview=preview))
    if ask == cards.ASK_STATS:
        return NinetyReply(cards.render_stats(read_record(now), preview=preview))
    snapshot, fault = await _reading(engine, preview, now)
    if snapshot is None:
        return NinetyReply(cards.no_reading_text(preview=preview))
    if ask == cards.ASK_BOARD or symbol is None:
        return NinetyReply(cards.render_board(snapshot, now, preview=preview, fault=fault))
    text = cards.render_symbol_text(snapshot, symbol, now, preview=preview)
    data = card_data(snapshot, symbol, now)
    if data is None:
        return NinetyReply(text)
    try:
        png = render_v21_card(data, "A")
    except Exception as exc:  # noqa: BLE001 - a card that will not draw is sent as text
        logger.warning("v2.1 90m card did not draw: %s", type(exc).__name__)
        png = b""
    if not png:
        return NinetyReply(text)
    return NinetyReply(text, png, cards.card_caption(snapshot, symbol, now, preview=preview))

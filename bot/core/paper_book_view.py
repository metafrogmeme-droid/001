"""Which book a person is shown, and how a card says "this one is paper".

ONE READING, because three surfaces ask it: `/orders` (and the `get_orders`
tool) in `bot/core/open_orders.py`, `/positions` in
`bot/skills/trading_commands.py`, and the website's positions door in
`bot/web/user_gateway.py`. Each asked "is the bot live and does this caller
resolve to an executor?" and, on yes, read the exchange and nothing else. So an
admin with `/paper on` holding a resting paper limit (`TI-15b817c9`, the owner's
report of 19 December 2026) was told "No pending orders on Bitget right now"
by one command and "No open positions or pending orders right now" by the
other, while the order sat on their own practice book.

TWO BOOKS, AND NEITHER HIDES THE OTHER:

* the caller's PRACTICE book is read for every person, in every state;
* the VENUE is asked unless the caller's confirms are paper AND the bot's own
  records track nothing live for them. There is then nothing of theirs on the
  exchange that this bot knows of, and asking it is what produced the report;
* a practice caller the bot still tracks a live position or order for (an
  admin who turned `/paper on` with a trade open) is shown BOTH. Hiding an
  open live position behind the paper toggle is the same defect, reversed.

A BUTTON ON A `[PAPER]` CARD NAMES THE PAPER BOOK. The Close/Cancel/Details
callbacks carry an ident, and the handlers try the caller's LIVE executor
first: tracked positions by id or by pair, then the venue's own positions by
pair. A paper position's ident is its pair, so "Close" on a `[PAPER]` BTCUSDT
card, tapped by somebody who also holds BTCUSDT live, would have closed the
live one. `paper_ident` marks the ident, and the handlers skip the live
executor and the venue entirely for a marked one (`split_paper_ident`).
"""
from __future__ import annotations

from typing import Any

#: The label every paper row, card and section carries.
PAPER_TAG = "[PAPER]"

#: The marker on a callback ident that names the practice book. Lower case
#: with a dot: no trade id (``TI-…``) and no pair spelling starts with it.
PAPER_IDENT_PREFIX = "paper."

#: The line above a practice book shown to a caller whose executor was not
#: asked (see `book_view`).
PRACTICE_VENUE_NOT_ASKED = (
    "\U0001f3af Your confirms are paper, so this is your practice book. The bot "
    "tracks no live order or position for you, and the exchange was not asked.")


def paper_ident(ident: Any) -> str:
    """The callback ident for a row on the practice book."""
    return f"{PAPER_IDENT_PREFIX}{ident}"


def split_paper_ident(ident: str) -> tuple[str, bool]:
    """``(ident, names_the_paper_book)``. An unmarked ident is returned as it
    came: cards sent before the marker existed keep working as they did."""
    if isinstance(ident, str) and ident.startswith(PAPER_IDENT_PREFIX):
        return ident[len(PAPER_IDENT_PREFIX):], True
    return ident, False


def is_person(user_id: Any) -> bool:
    """A real caller. ``""`` and ``"auto"`` are the unattended contexts, for
    which `confirm_is_practice` answers about the bot, not about anybody."""
    return isinstance(user_id, str) and user_id not in ("", "auto")


def confirms_are_paper(engine, user_id: Any) -> bool:
    """Whether this person's confirm is a paper fill, by the engine's one
    reading (`confirm_is_practice`). Only a real ``True`` counts: a reading
    that raised, or an engine that has none, is not practice, and the caller
    is then shown the live account they resolve to, as before."""
    if not is_person(user_id):
        return False
    try:
        return engine.confirm_is_practice(user_id) is True
    except Exception:
        return False


def tracks_nothing_live(executor) -> bool:
    """Whether this executor's own records hold no live position and no
    pending live order. A record that cannot be read is not "nothing": the
    venue is then asked."""
    try:
        return len(executor._positions) == 0
    except Exception:
        return False


def book_view(engine, user_id: Any, executor) -> tuple[bool, bool]:
    """``(practice, ask_venue)`` for a caller on a LIVE bot.

    ``practice``: their confirms are paper, so the paper book leads the card.
    ``ask_venue``: `executor` (the one this caller may VIEW, or None) is read.
    It is not read when there is none, and not when the caller's confirms are
    paper and it tracks nothing live for them.
    """
    practice = confirms_are_paper(engine, user_id)
    if executor is None:
        return practice, False
    return practice, not (practice and tracks_nothing_live(executor))

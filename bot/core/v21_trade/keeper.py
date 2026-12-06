"""The keeper loop: one pass of the desk's keeper every half minute, told to the admin.

The pass itself is ``desk.keep``; it protects and books and opens nothing.
This module only repeats it and decides what is worth saying: an event is
told once, not every thirty seconds for as long as it stays true. The one
exception is a position with no stop, which is said again every ten minutes
until it has one, because a single message can be missed.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from . import book, cards, desk

KEEP_EVERY_S = 30.0
#: A position without a stop is told again after this many passes of saying nothing.
REMIND_PASSES = 20

log = logging.getLogger(__name__)

#: What was last told per (admin id, ticket): the word, and the passes it has stayed unchanged.
Said = dict[tuple[str, str], tuple[str, int]]


def fresh_lines(events: list[dict], said: Said) -> list[tuple[str, str]]:
    """(admin id, line) for each event worth telling now, updating ``said`` in place.

    A record the pass has nothing to say about is forgotten, so the same
    trouble coming back later is told again.
    """
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for event in events:
        admin, word = str(event.get("admin") or ""), str(event.get("word") or "")
        record = event.get("record")
        record = record if isinstance(record, dict) else {}
        key = (admin, str(record.get("ticket") or ""))
        seen.add(key)
        last = said.get(key)
        if last is not None and last[0] == word:
            no_stop = record.get("state") == book.STATE_UNPROTECTED
            if not no_stop or last[1] + 1 < REMIND_PASSES:
                said[key] = (word, last[1] + 1)
                continue
        said[key] = (word, 0)
        line = cards.keeper_line(event)
        if admin and line is not None:
            out.append((admin, line))
        else:
            log.warning("v2.1 keeper: %s (no one to tell)", word)
    for key in [key for key in said if key not in seen]:
        del said[key]
    return out


async def run_keeper(held: desk.Desk, deliver: Callable[[str, str], Awaitable[None]], *,
                     every_s: float = KEEP_EVERY_S,
                     pause: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """Keep until cancelled. A pass that fails is logged by its class and tried again."""
    said: Said = {}
    while True:
        try:
            for admin, line in fresh_lines(await desk.keep(held), said):
                try:
                    await deliver(admin, line)
                except Exception as exc:
                    log.warning("v2.1 keeper: a notice was not delivered (%s)",
                                type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("v2.1 keeper pass failed: %s", type(exc).__name__)
        await pause(every_s)

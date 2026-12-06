"""The kill switch of the admin v2.1 path, and the one question asked before an order.

A file in the bot's state directory. While it exists no order of this path
opens exposure; closing and protecting an open position keep working, which
is what a kill switch is for. A location that cannot be read counts as
engaged. The bot-wide halt (``/halt``, the breakers) refuses the same way,
through the executor's own reading, which also fails closed.

:func:`opening_refusal` is asked again immediately before every order that
opens exposure, not only when the ticket is drawn: a switch thrown between
the OK and the order must stop the order.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from bot.utils.paths import state_path

REASON_KILL = "the v2.1 kill switch is engaged"
REASON_HALT = "the bot is halted"


def kill_path() -> Path:
    return state_path("data/admin_v21_trade.KILL")


def engaged(path: Path | None = None) -> bool:
    """Whether the kill file exists. A location that cannot be read counts as engaged."""
    try:
        return os.path.lexists(kill_path() if path is None else path)
    except OSError:
        return True


def engage(by: str, now_ms: int, *, path: Path | None = None) -> bool:
    """Create the kill file. False when it was already there (it is never rewritten)."""
    target = kill_path() if path is None else path
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"by": str(by), "at_ms": int(now_ms)}, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return True


def release(*, path: Path | None = None) -> bool:
    """Remove the kill file. False when there was none."""
    try:
        os.unlink(kill_path() if path is None else path)
    except FileNotFoundError:
        return False
    return True


def opening_refusal(*, path: Path | None = None) -> str | None:
    """Why no order of this path may open exposure now, or None."""
    if engaged(path):
        return REASON_KILL
    from bot.core.live_executor import trading_halted
    if trading_halted():
        return REASON_HALT
    return None

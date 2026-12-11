"""LIVE_ADMIN_ONLY at a door: the one fail-closed answer to "does the owner's
rule that live trading is an admin's keep this account off it?"

The READING is the engine's, `RuneClawEngine.live_admin_only_refuses`: the
rule is in force (``getattr(CONFIG, "live_admin_only", True)``) and the caller
is not an operator (`_is_operator_user`). A member's confirm on a live engine
is a paper fill by it (`confirm_is_practice`). This module is how every other
door asks that reading -- the control pull, the web live gate behind
`/authority/status` and the operator's `/weblive` card, and the Telegram
commands that steer live trading -- so whoever confirms on paper is refused
the controls that steer live trading, and no door is told "ready" for them.

Each door used to carry its own copy of the fallback, and two copies of a
fail-closed rule are two answers that drift.

Fail closed, three ways:

* no reading to ask (a host built without the engine) -- nobody can be read
  as an admin, so the rule alone decides;
* a reading that raises -- refused, and said in the log by exception class;
* a reading that answers anything but ``False`` (``None``, a mock's
  attribute, a truthy string) -- refused: only a real ``False`` admits.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)


def rule_in_force() -> bool:
    """LIVE_ADMIN_ONLY as configured. Absent is in force: its default is on."""
    from bot.config import CONFIG
    return getattr(CONFIG, "live_admin_only", True) is not False


def reading_of(engine: Any) -> Optional[Callable[[str], Any]]:
    """The engine's reading, or None where the host has none to ask."""
    fn = getattr(engine, "live_admin_only_refuses", None)
    return fn if callable(fn) else None


def refuses(reading: Optional[Callable[[str], Any]], user_id: str) -> bool:
    """Whether the rule keeps ``user_id`` off live trading, asked of
    ``reading`` (`reading_of(engine)`); see the module docstring."""
    if reading is None:
        return rule_in_force()
    try:
        return reading(user_id) is not False
    except Exception as exc:
        log.warning("LIVE_ADMIN_ONLY: who %s is could not be read (%s) -- "
                    "refused", user_id, type(exc).__name__)
        return True

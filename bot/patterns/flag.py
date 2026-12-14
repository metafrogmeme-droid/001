"""``PATTERN_SIGNALS_ENABLED``. Off unless the value is ``1`` or ``true``.

Case and surrounding space are ignored, so ``True`` and `` 1 `` are on;
``yes``, ``on``, an empty value and an unset variable are off. While it is off
everyone is told :data:`NOT_ON` and an admin (``config.telegram.admin_ids``,
asked through the handler's ``_is_admin``) sees the feature with
:data:`BANNER` above it. No alert is sent while it is off, to anyone.

The website reads its own variable of the same name
(``app/lib/pattern_signals_flag.js``); the two are separate switches.
"""
from __future__ import annotations

import os
from typing import Mapping, Optional

FLAG = "PATTERN_SIGNALS_ENABLED"

#: What everyone who is not an admin is told while the flag is off.
NOT_ON = "Pattern signals are not on yet"
#: The line above everything an admin sees while the flag is off.
BANNER = "Admin preview. Not public."


def _on(raw: object) -> bool:
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true")


def flag_on(env: Optional[Mapping[str, str]] = None) -> bool:
    """True only for ``1`` or ``true`` (any case). Unknown or unreadable is off."""
    try:
        src = env if env is not None else os.environ
        return _on(src.get(FLAG))
    except Exception:  # noqa: BLE001 — an environment nobody could read is off
        return False

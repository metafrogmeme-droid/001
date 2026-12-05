"""CLAW_GUARD_ENABLED. Off unless the value is exactly ``1`` or ``true``.

``yes`` and ``on`` stay off. Unset is off. While the flag is off the check
is admin-only. The trade-only key stays admin-only either way.

CLAW_GUARD_OUTBOUND_ENABLED is a second flag with the same rule. It turns on
the reply and request checks in the chat tool executor and nothing else.
Neither flag turns the other on.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

FLAG = "CLAW_GUARD_ENABLED"
OUTBOUND_FLAG = "CLAW_GUARD_OUTBOUND_ENABLED"
_ON = frozenset({"1", "true"})


def flag_on(env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the check is on for everyone. Unset is off."""
    source = os.environ if env is None else env
    return str(source.get(FLAG, "")).strip().lower() in _ON


def outbound_flag_on(env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the reply and request checks run in the chat tool executor. Unset is off."""
    source = os.environ if env is None else env
    return str(source.get(OUTBOUND_FLAG, "")).strip().lower() in _ON

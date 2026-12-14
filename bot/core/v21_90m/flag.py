"""``V21_90M_VIEW_ENABLED``. Off unless the value is ``1`` or ``true``.

``yes``, ``on`` and anything else stay off; so does a value that is not text
and an environment that cannot be read. While it is off the feed task does
not start, nothing is pushed to the website, ``/v21 90m`` answers that the
view is not on yet, and an admin sees the view with the banner "Admin
preview. Not public." The flag turns on a read-only view; it arms nothing.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

FLAG = "V21_90M_VIEW_ENABLED"
#: The one sentence every surface answers with while the flag is off.
OFF_NOTE = "The 90m view is not on yet."


def flag_on(env: Mapping[str, str] | None = None) -> bool:
    """True only for ``1`` or ``true``, ignoring case and surrounding space."""
    source = os.environ if env is None else env
    try:
        raw = source.get(FLAG)
    except Exception:  # noqa: BLE001 - an environment that cannot be read is off
        return False
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in ("1", "true")

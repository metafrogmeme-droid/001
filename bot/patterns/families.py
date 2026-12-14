"""The twelve pattern families of pattern rulebook v3, and their names.

One reading of "which pattern is this and what is it called": the feed
validator asks it which family keys and directions exist, and the card asks
it for the name it prints. ``None`` is a direction the rulebook defines no
setup for (an ascending triangle breaks up, a cup and handle is bullish
only); a signal in that direction is refused.

Source: the approved signal-card design (12 Dec 2026), ``lib/patterns.js``
``FAMILIES``, which takes the names from the rulebook's Patterns sheet.
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

#: family key -> (long name, short name)
FAMILIES: Dict[str, Tuple[Optional[str], Optional[str]]] = {
    "head_shoulders": ("Inverse Head & Shoulders", "Head & Shoulders"),
    "double": ("Double Bottom", "Double Top"),
    "triple": ("Triple Bottom", "Triple Top"),
    "ascending_triangle": ("Ascending Triangle", None),
    "descending_triangle": (None, "Descending Triangle"),
    "symmetrical_triangle": ("Symmetrical Triangle", "Symmetrical Triangle"),
    "flag": ("Bull Flag", "Bear Flag"),
    "pennant": ("Bull Pennant", "Bear Pennant"),
    "wedge": ("Falling Wedge", "Rising Wedge"),
    "cup_handle": ("Cup & Handle", None),
    "range": ("Range / Rectangle", "Range / Rectangle"),
    "ict_swing_stack": ("ICT Swing Stack", "ICT Swing Stack"),
}


def name_for(pattern: str, direction: str) -> Optional[str]:
    """The rulebook's name for ``pattern`` in ``direction``, or None."""
    pair = FAMILIES.get(pattern)
    if pair is None:
        return None
    if direction == "long":
        return pair[0]
    if direction == "short":
        return pair[1]
    return None


def family_label(pattern: str) -> str:
    """A family's label for a filter or a scoreboard row: both names when the
    rulebook defines two, else the one it defines."""
    long_name, short_name = FAMILIES.get(pattern, (None, None))
    names = [n for n in (long_name, short_name) if n]
    if not names:
        return pattern
    if len(names) == 2 and names[0] != names[1]:
        return f"{names[0]} / {names[1]}"
    return names[0]

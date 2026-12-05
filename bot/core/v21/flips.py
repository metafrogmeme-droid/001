"""Which changes of side are announced: a flip, at most once per signal bar.

Ported from ``Engine._apply_signal`` (runeclaw-bitget-bot at ``93d6c5dd``) as
live runs it: ``initial_entry`` is ``on_flip`` and there is no flip guard.

* The first time a symbol is read, its side is recorded and nothing is
  announced. Nobody saw it change.
* The same side again is nothing.
* A change of side is a flip, unless a flip was already recorded on the same
  signal bar. Then the record stays on the side that flip went to and the
  change waits for the next bar, as live's target does.
* A row that was not read changes nothing. Unread is not a side.

A flip names a symbol, the two sides and the bar. It carries no size and no
order. The record of sides is one JSON file, written through
``update_json_store``: a file that is there and will not read is never written
over, and nothing is announced from it. A flip is announced only once it is on
that record, so a write that did not land cannot announce the same flip on
every reading.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bot.utils.json_store import update_json_store
from bot.utils.paths import state_path

from . import recipe
from .snapshot import STATE_READ

RECORD_VERSION = 1

_SIDES = (recipe.LONG, recipe.SHORT)


def flip_record_path() -> Path:
    """Where the record of sides lives: the bot's own state directory."""
    return state_path("data/v21_flip_state.json")


def _record_fault(data: Any) -> str:
    """Why a parsed file is not this record; ``""`` when it is."""
    version = data.get("v")
    if version is not None and version != RECORD_VERSION:
        return "unknown record version"
    if not isinstance(data.get("symbols", {}), dict):
        return "symbols is not a map"
    return ""


def apply_rows(record: dict, rows: Iterable[Mapping]) -> tuple[list[dict], bool]:
    """Apply one reading to ``record`` in place.

    Returns the flips of this reading and whether the record changed. A record
    entry that does not hold a side is a first sight: what was there cannot be
    told, so nobody can say the side changed.
    """
    changed = False
    if record.get("v") != RECORD_VERSION:
        record["v"] = RECORD_VERSION
        changed = True
    symbols = record.setdefault("symbols", {})
    flips: list[dict] = []
    for row in rows:
        if row.get("state") != STATE_READ:
            continue
        side = row.get("side")
        if side not in _SIDES:
            continue
        symbol, bar_ts = row["symbol"], row["bar_ts"]
        held = symbols.get(symbol)
        known = held.get("side") if isinstance(held, dict) else None
        if known not in _SIDES:
            symbols[symbol] = {"side": side, "last_flip_bar": None}
            changed = True
            continue
        if side == known:
            continue
        if held.get("last_flip_bar") == bar_ts:
            # The second change inside one signal bar: held back until the next.
            continue
        symbols[symbol] = {"side": side, "last_flip_bar": bar_ts}
        changed = True
        flips.append({
            "symbol": symbol,
            "base": row["base"],
            "tier": row["tier"],
            "from_side": known,
            "side": side,
            "bar_ts": bar_ts,
        })
    return flips, changed


def record_reading(rows: Sequence[dict], *, path: Path | None = None) -> list[dict]:
    """Put one reading on the record and return the flips to announce.

    Every read row gets ``acted_side``: the side on the record after this
    reading. An unreadable record raises ``StoreUnreadable`` and a write that
    did not land raises ``OSError``; either way no row is touched and nothing
    is announced.
    """
    flips: list[dict] = []

    def change(record: dict) -> bool:
        found, changed = apply_rows(record, rows)
        flips.extend(found)
        return changed

    record, _written = update_json_store(
        flip_record_path() if path is None else path, change, check=_record_fault)
    sides = record.get("symbols", {})
    for row in rows:
        held = sides.get(row.get("symbol"))
        if row.get("state") == STATE_READ and isinstance(held, dict):
            row["acted_side"] = held.get("side")
    return flips

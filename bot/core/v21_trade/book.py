"""The durable book of the admin v2.1 path: one record per ticket, per admin.

A record is written BEFORE its order is sent and is never deleted while its
day is still counted, so three things are read from one place:

* the journal (an entry that was sent and whose outcome this process never
  learned is found again and resolved);
* the admin's own positions (nobody else's: every read takes the admin's id,
  and no id means no book, never somebody's);
* the day's usage. There is no separate counter: the margin and the number
  of orders used today are summed from the records, so a refused or unfilled
  order gives its room back by changing its own record.

Decimals are text. A book that cannot be read raises ``StoreUnreadable``:
no order is placed against a ledger nobody could read.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from bot.utils.json_store import load_json_store, update_json_store
from bot.utils.paths import state_path

from .flags import Caps

BOOK_VERSION = 1

#: The entry is reserved or on its way; its margin is held against the day.
STATE_ENTRY_SENT = "entry_sent"
#: Filled (in full or in part) and protected by its stop.
STATE_OPEN = "open"
#: The entry ended with nothing filled. It holds no margin and counts as no order.
STATE_UNFILLED = "unfilled"
#: Filled, and neither a stop nor a flattening close could be placed.
STATE_UNPROTECTED = "unprotected"
#: A close was sent and its outcome is not on record yet.
STATE_CLOSING = "closing"
STATE_CLOSED = "closed"

#: States with exposure, or with an order whose outcome is unknown.
LIVE_STATES = (STATE_ENTRY_SENT, STATE_OPEN, STATE_UNPROTECTED, STATE_CLOSING)
#: States that hold margin against the day and count as one of its orders.
COUNTED_STATES = (STATE_ENTRY_SENT, STATE_OPEN, STATE_UNPROTECTED, STATE_CLOSING, STATE_CLOSED)

#: Finished records older than this many days are dropped on the next write.
KEEP_DAYS = 14

_LOCK = threading.Lock()


def book_path() -> Path:
    """Where the book lives: the bot's own state directory."""
    return state_path("data/admin_v21_trade_book.json")


def utc_day(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _fault(data: Any) -> str:
    """Why a parsed file is not this book; ``""`` when it is."""
    version = data.get("v")
    if version is not None and version != BOOK_VERSION:
        return "unknown book version"
    admins = data.get("admins", {})
    if not isinstance(admins, dict):
        return "admins is not a map"
    for book in admins.values():
        if not isinstance(book, dict) or not isinstance(book.get("records", {}), dict):
            return "an admin's records are not a map"
    return ""


def _admin_id(admin_id: Any) -> str:
    """The key an admin's book is kept under. No id is no book, never a default one."""
    text = str(admin_id).strip() if admin_id is not None else ""
    if not text or not text.isascii() or not text.isdigit():
        raise ValueError("an admin's book is keyed by a numeric Telegram id")
    return text


def records(admin_id: Any, *, path: Path | None = None) -> dict[str, dict]:
    """A copy of ``admin_id``'s records, by ticket. Raises when the book is unreadable."""
    key = _admin_id(admin_id)
    data = load_json_store(book_path() if path is None else path, check=_fault)
    held = data.get("admins", {}).get(key, {}).get("records", {})
    return {ticket: dict(record) for ticket, record in held.items()}


def admins_with_live_records(*, path: Path | None = None) -> list[str]:
    """Every admin id holding a record with exposure or an unknown outcome."""
    data = load_json_store(book_path() if path is None else path, check=_fault)
    return sorted(
        admin for admin, book in data.get("admins", {}).items()
        if any(r.get("state") in LIVE_STATES for r in book.get("records", {}).values()))


def day_usage(held: dict[str, dict], mode: str, day: str) -> tuple[Decimal, int]:
    """Margin held against ``day`` in ``mode``, and the number of orders it counts."""
    margin, count = Decimal(0), 0
    for record in held.values():
        if (record.get("mode") == mode and record.get("day") == day
                and record.get("state") in COUNTED_STATES):
            margin += Decimal(str(record["margin"]))
            count += 1
    return margin, count


def _update(admin_id: Any, change: Callable[[dict[str, dict]], Any], path: Path | None) -> None:
    key = _admin_id(admin_id)

    def apply(data: dict) -> Any:
        data.setdefault("v", BOOK_VERSION)
        held = data.setdefault("admins", {}).setdefault(key, {}).setdefault("records", {})
        return change(held)

    with _LOCK:
        update_json_store(book_path() if path is None else path, apply, check=_fault)


def _prune(held: dict[str, dict], today: str) -> None:
    cutoff = datetime.strptime(today, "%Y-%m-%d").toordinal() - KEEP_DAYS
    for ticket in [t for t, r in held.items() if r.get("state") not in LIVE_STATES
                   and datetime.strptime(str(r.get("day")), "%Y-%m-%d").toordinal() < cutoff]:
        del held[ticket]


def reserve(admin_id: Any, record: dict, caps: Caps, *, path: Path | None = None) -> str | None:
    """Put ``record`` on the book if the day has room for it. The reason when it has not.

    One read-check-write under a lock, so two confirms cannot both pass a cap
    that has room for one, and cannot both open the same market. The record
    goes on in ``entry_sent`` holding its whole margin; :func:`amend` gives
    back what the order did not use.
    """
    refusal: list[str] = []

    def change(held: dict[str, dict]) -> Any:
        ticket, mode, day = record["ticket"], record["mode"], record["day"]
        if ticket in held:
            refusal.append("this ticket is already on the book")
            return False
        if any(r.get("mode") == mode and r.get("symbol") == record["symbol"]
               and r.get("state") in LIVE_STATES for r in held.values()):
            refusal.append("you already hold this market through this path")
            return False
        margin, count = day_usage(held, mode, day)
        want = Decimal(str(record["margin"]))
        if want > caps.max_order_margin:
            refusal.append(
                f"the order's margin is above the per-order cap of {caps.max_order_margin} USDT")
            return False
        if count + 1 > caps.max_daily_orders:
            refusal.append(
                f"today's {caps.max_daily_orders} orders are used ({count} placed)")
            return False
        if margin + want > caps.max_daily_margin:
            refusal.append(
                f"today's margin cap of {caps.max_daily_margin} USDT has "
                f"{caps.max_daily_margin - margin} USDT left")
            return False
        _prune(held, day)
        held[ticket] = dict(record) | {"state": STATE_ENTRY_SENT}
        return True

    _update(admin_id, change, path)
    return refusal[0] if refusal else None


def amend(admin_id: Any, ticket: str, changes: dict, *, path: Path | None = None) -> dict:
    """Change fields of one record of ``admin_id`` and return the record as written."""
    out: dict = {}

    def change(held: dict[str, dict]) -> Any:
        if ticket not in held:
            raise KeyError("no such ticket on this admin's book")
        held[ticket].update(changes)
        out.update(held[ticket])
        return True

    _update(admin_id, change, path)
    return out

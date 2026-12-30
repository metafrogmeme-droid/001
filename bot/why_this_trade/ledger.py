"""The card's two files: the day's spend against its cap, and the card kept
for each signal.

Both are whole-file JSON stores read and written through
``bot/utils/json_store.py``, so both have its three states. A file that is
there and will not read is never written over, and it is never read as
empty: an unreadable spend ledger is not "nothing spent today", and an
unreadable card store is not "this signal was never asked about". Either one
means no card.

THE SPEND IS RESERVED BEFORE IT IS MADE. ``SpendLedger.reserve`` books the
most a signal's calls can cost (every prompt token and every allowed output
token, at the configured prices) and refuses when that would pass the day's
cap. After the calls, ``settle`` lowers the booking to what the provider
reported. A call that reported no usage, or was cut off by the timeout,
stays booked at the reservation: unmeasured is not free. So the figure on
file can be above what was spent and is never below it.

THE LEDGER IS THIS FEATURE'S OWN. It is not the engine's ``CostTracker``: a
card's spend booked there would count against the dollar budget the analysis
reads, and an explanation could then switch the analysis to its rule
fallback. The card must not be able to change a signal.

A SIGNAL IS ASKED ABOUT ONCE. ``CardStore.claim`` writes ``pending`` for a
signal before the first call and ``finish`` replaces it with the card or
with why there is none. A second request for the same signal reads that
entry and makes no call, in this process or after a restart, so a signal
costs three calls at most.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Optional

from bot.utils.atomic_write import StrPath
from bot.utils.json_store import (
    READ,
    StoreUnreadable,
    read_json_store,
    update_json_store,
)
from bot.utils.paths import state_path

logger = logging.getLogger(__name__)

def spend_path() -> Path:
    """Where the day's spend is kept: the bot's own state directory."""
    return state_path("data/why_this_trade_spend.json")


def cards_path() -> Path:
    """Where the card kept for each signal lives."""
    return state_path("data/why_this_trade_cards.json")


# ── reserve / claim outcomes ────────────────────────────────────────────────
RESERVED = "reserved"
CAP_REACHED = "cap_reached"
CLAIMED = "claimed"
EXISTS = "exists"
STORE_UNREADABLE = "unreadable"   # the file is there and will not read
STORE_UNWRITTEN = "unwritten"     # the write did not land

# ── a kept card's status ────────────────────────────────────────────────────
PENDING = "pending"
READY = "ready"
FAILED = "failed"

#: The most signals the card store keeps; the oldest go first.
MAX_CARDS = 2000


def _amount(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if v == v and v >= 0 and v != float("inf") else None


def _spend_check(data: dict) -> str:
    if not isinstance(data.get("day"), str):
        return "no day"
    if _amount(data.get("spent_usdt")) is None:
        return "no spent_usdt"
    signals = data.get("signals")
    if isinstance(signals, bool) or not isinstance(signals, int) or signals < 0:
        return "no signals count"
    return ""


def _cards_check(data: dict) -> str:
    return "" if isinstance(data.get("cards"), dict) else "no cards map"


class SpendLedger:
    """One UTC day's spend, in USDT, on disk."""

    def __init__(self, path: StrPath) -> None:
        self._path = path
        self._lock = threading.Lock()

    def reserve(self, amount: float, cap: float, day: str) -> str:
        """Book ``amount`` for ``day`` unless the day's total would pass
        ``cap``. ``RESERVED``, ``CAP_REACHED``, or why the file could not
        say. Another day's figures are dropped: the cap is per day."""
        booked = _amount(amount)
        limit = _amount(cap)
        if booked is None or limit is None:
            return CAP_REACHED
        outcome = RESERVED

        def change(data: dict) -> Any:
            nonlocal outcome
            if data.get("day") != day:
                data.clear()
                data.update({"day": day, "spent_usdt": 0.0, "signals": 0})
            spent = float(data["spent_usdt"])
            if spent + booked > limit + 1e-12:
                outcome = CAP_REACHED
                return False
            data["spent_usdt"] = round(spent + booked, 8)
            data["signals"] += 1
            return None

        with self._lock:
            try:
                update_json_store(self._path, change, check=self._check_or_fresh)
            except StoreUnreadable as exc:
                logger.warning("why-this-trade spend ledger unreadable (%s): "
                               "no card until it reads", exc.detail)
                return STORE_UNREADABLE
            except OSError as exc:
                logger.warning("why-this-trade spend ledger not written (%s)",
                               type(exc).__name__)
                return STORE_UNWRITTEN
        return outcome

    @staticmethod
    def _check_or_fresh(data: dict) -> str:
        # An empty object is a fresh start (`{}` written by hand); anything
        # else must be this ledger.
        return "" if not data else _spend_check(data)

    def booked(self, day: str) -> tuple[str, Optional[float], Optional[int]]:
        """What is booked for ``day``, read and never written:
        ``(state, spent_usdt, signals)``.

        ``state`` is ``json_store``'s word. With no ledger on file, or one
        that will not read, both figures are None: neither is a measured
        zero. A ledger that reads and holds another day's figures answers
        0.0 and 0, because nothing was booked on ``day``; the file is left
        as it is, and the next reservation is what starts the new day.
        """
        r = read_json_store(self._path, check=self._check_or_fresh)
        if r.state != READ:
            return r.state, None, None
        if r.data.get("day") != day:
            return READ, 0.0, 0
        return READ, float(r.data["spent_usdt"]), int(r.data["signals"])

    def settle(self, reserved: float, actual: float, day: str) -> None:
        """Lower a reservation to the measured cost. Never raises the day's
        figure, and never moves another day's."""
        booked = _amount(reserved)
        spent = _amount(actual)
        if booked is None or spent is None or spent >= booked:
            return

        def change(data: dict) -> Any:
            if data.get("day") != day or _amount(data.get("spent_usdt")) is None:
                return False
            data["spent_usdt"] = round(
                max(0.0, float(data["spent_usdt"]) - (booked - spent)), 8)
            return None

        with self._lock:
            try:
                update_json_store(self._path, change, check=self._check_or_fresh)
            except (StoreUnreadable, OSError) as exc:
                # The reservation stays booked: the higher figure.
                logger.warning("why-this-trade spend ledger not settled (%s)",
                               type(exc).__name__)


class CardStore:
    """The card kept for each signal, by the signal's key."""

    def __init__(self, path: StrPath) -> None:
        self._path = path
        self._lock = threading.Lock()

    def _update(self, change: Any) -> str:
        with self._lock:
            try:
                update_json_store(self._path, change, check=self._check_or_fresh,
                                  ensure_ascii=False)
            except StoreUnreadable as exc:
                logger.warning("why-this-trade card store unreadable (%s): "
                               "no card until it reads", exc.detail)
                return STORE_UNREADABLE
            except OSError as exc:
                logger.warning("why-this-trade card store not written (%s)",
                               type(exc).__name__)
                return STORE_UNWRITTEN
        return ""

    @staticmethod
    def _check_or_fresh(data: dict) -> str:
        return "" if not data else _cards_check(data)

    def claim(self, key: str, created_at: str) -> tuple[str, Optional[dict]]:
        """Mark ``key`` as being written, unless it already has an entry.

        ``(CLAIMED, None)`` when this call may write the card,
        ``(EXISTS, entry)`` when the signal was asked about before, or the
        store's own word when the file could not say.
        """
        found: Optional[dict] = None

        def change(data: dict) -> Any:
            nonlocal found
            cards = data.setdefault("cards", {})
            entry = cards.get(key)
            if isinstance(entry, dict):
                found = dict(entry)
                return False
            cards[key] = {"status": PENDING, "created_at": created_at}
            for old in list(cards)[:max(0, len(cards) - MAX_CARDS)]:
                del cards[old]
            return None

        problem = self._update(change)
        if problem:
            return problem, None
        return (EXISTS, found) if found is not None else (CLAIMED, None)

    def finish(self, key: str, entry: dict) -> bool:
        """Replace ``key``'s entry. False when the write did not land; the
        entry on file then stays ``pending``, which is also never retried."""

        def change(data: dict) -> Any:
            data.setdefault("cards", {})[key] = dict(entry)
            return None

        return not self._update(change)

    def release(self, key: str) -> None:
        """Drop a ``pending`` entry no call was made for, so the signal may
        be asked about later."""

        def change(data: dict) -> Any:
            cards = data.get("cards")
            if not isinstance(cards, dict):
                return False
            entry = cards.get(key)
            if not isinstance(entry, dict) or entry.get("status") != PENDING:
                return False
            del cards[key]
            return None

        self._update(change)

    def card_on_file(self, key: str) -> tuple[str, Optional[dict]]:
        """``(state, entry)``: the store's state (``json_store``'s three
        words) and this signal's entry, None when it has none."""
        r = read_json_store(self._path, check=self._check_or_fresh)
        if r.state != READ:
            return r.state, None
        entry = (r.data.get("cards") or {}).get(key)
        return r.state, dict(entry) if isinstance(entry, dict) else None

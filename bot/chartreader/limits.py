"""Per-user limits for the ChartReader beta: so many requests in 24 hours, and
a gap between two.

In memory only. A restart forgets the counts, which is the price of this
feature writing no file. The window is the last 24 hours, not a calendar day.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

DAY_SECONDS = 86_400.0
GAP = "gap"
DAILY = "daily"

#: Above this many users the ones with nothing inside the window are dropped.
_PRUNE_ABOVE = 2_000


@dataclass(frozen=True)
class Refusal:
    kind: str               # GAP or DAILY
    retry_after_s: float    # seconds until a request would be let through


class Limiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._stamps: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def _window(self, user: str, now: float) -> List[float]:
        return [t for t in self._stamps.get(user, ()) if now - t < DAY_SECONDS]

    @staticmethod
    def _judge(window: List[float], now: float, daily: int, gap: float) -> Optional[Refusal]:
        if window and now - window[-1] < gap:
            return Refusal(GAP, gap - (now - window[-1]))
        if len(window) >= daily:
            return Refusal(DAILY, DAY_SECONDS - (now - window[-daily]))
        return None

    def refusal(self, user: str, daily: int, gap: float) -> Optional[Refusal]:
        """Why a request now would be refused, or None. Spends nothing."""
        with self._lock:
            now = self._clock()
            return self._judge(self._window(user, now), now, daily, gap)

    def spend(self, user: str, daily: int, gap: float) -> Optional[Refusal]:
        """Spend one request, or say why not."""
        with self._lock:
            now = self._clock()
            window = self._window(user, now)
            refused = self._judge(window, now, daily, gap)
            if refused is None:
                self._stamps[user] = window + [now]
                if len(self._stamps) > _PRUNE_ABOVE:
                    self._stamps = {u: w for u, w in self._stamps.items() if w and now - w[-1] < DAY_SECONDS}
            return refused

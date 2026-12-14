"""Who switched a signal source off on Telegram, read from the website.

The website's MySQL is the one store of per-source signal preferences
(``app/lib/signal_prefs.js``): a member switches a source off from the
Account panel or from ``/signals settings`` here. The bot reads one answer,
``{source: [telegram id, ...]}`` for LINKED accounts only, through
``website_sync.fetch_signal_telegram_off``, and keeps it for a minute.

THREE STATES, NOT TWO. ``off_for(source)`` is the set of chats that switched
that source off; an empty set is a reading ("nobody did"). ``None`` means
there is nothing to go by: no answer has ever been read, or the answer had
no entry for that source. The caller then sends exactly as it did before
this existed (every watching chat), which is the side to err on for a
signal: a member who switched it off may get one more, and nobody who asked
for it is dropped because the website was slow.

A FAILED READ KEEPS THE LAST GOOD ANSWER, and says so once: one WARNING per
failure streak naming the class (or the HTTP status), never a body. A
refresh never runs on the alert path: ``refresh_if_stale`` starts one on a
daemon thread and the dispatch reads whatever is held now.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Mapping, Optional

logger = logging.getLogger(__name__)

#: Seconds an answer is used before the next read is started.
TTL_S = 60.0

Fetch = Callable[[], Mapping[str, frozenset[str]]]


class SignalPrefs:
    """The bot's copy of who switched which source off on Telegram."""

    def __init__(self, fetch: Fetch, *, ttl_s: float = TTL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch = fetch
        self._ttl_s = float(ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._good: Optional[dict[str, frozenset[str]]] = None
        self._tried_at: Optional[float] = None
        self._failing = False
        self._in_flight = False

    # ── reading ────────────────────────────────────────────────────────────

    def off_for(self, source: str) -> Optional[frozenset[str]]:
        """Telegram ids that switched ``source`` off, or None (nothing to go by)."""
        with self._lock:
            if self._good is None:
                return None
            return self._good.get(source)

    def stale(self) -> bool:
        with self._lock:
            return self._tried_at is None or self._clock() - self._tried_at >= self._ttl_s

    # ── refreshing ─────────────────────────────────────────────────────────

    def refresh(self) -> bool:
        """Read the website now (blocking). True when a good answer was taken."""
        with self._lock:
            self._tried_at = self._clock()
        try:
            answer = self._fetch()
            parsed = _parse(answer)
        except Exception as exc:  # noqa: BLE001 - the class is the reading
            self._failed(getattr(exc, "reading", None) or type(exc).__name__)
            return False
        with self._lock:
            self._good = parsed
            recovered = self._failing
            self._failing = False
        if recovered:
            logger.info("Signal preferences readable again.")
        return True

    def refresh_if_stale(self) -> None:
        """Start a refresh on a daemon thread when the copy is stale. Never blocks."""
        with self._lock:
            if self._in_flight:
                return
            if self._tried_at is not None and self._clock() - self._tried_at < self._ttl_s:
                return
            self._in_flight = True

        def _run() -> None:
            try:
                self.refresh()
            finally:
                with self._lock:
                    self._in_flight = False

        threading.Thread(target=_run, name="signal-prefs", daemon=True).start()

    def note(self, tg_id: str, source: str, telegram: bool) -> None:
        """Apply a switch the website just took, so it holds before the next read."""
        with self._lock:
            if self._good is None or source not in self._good:
                return
            ids = set(self._good[source])
            if telegram:
                ids.discard(str(tg_id))
            else:
                ids.add(str(tg_id))
            self._good = {**self._good, source: frozenset(ids)}

    def _failed(self, reading: str) -> None:
        with self._lock:
            first = not self._failing
            self._failing = True
            kept = self._good is not None
        if first:
            logger.warning(
                "Signal preferences unreadable (%s): %s.", reading,
                "using the last answer read" if kept
                else "nothing read yet, so every watching chat gets every signal")


def _parse(answer: object) -> dict[str, frozenset[str]]:
    """``{source: frozenset(ids)}`` from an answer, or a ValueError."""
    if not isinstance(answer, Mapping):
        raise ValueError("not a map")
    out: dict[str, frozenset[str]] = {}
    for source, ids in answer.items():
        if not isinstance(source, str) or isinstance(ids, (str, bytes)):
            raise ValueError("not a source map")
        members = list(ids)
        if not all(isinstance(i, str) and i for i in members):
            raise ValueError("not a list of ids")
        out[source] = frozenset(members)
    return out


__all__ = ["SignalPrefs", "TTL_S"]

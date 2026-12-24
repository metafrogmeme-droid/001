"""
RUNECLAW Macro Calendar -- hardcoded 2026-2027 schedule + risk state machine.

Risk states are computed from proximity to scheduled events:
  NORMAL:                 No event within 24h
  PRE_EVENT_CAUTION:      Within 24h before event
  EVENT_LOCKDOWN:         30min before to 30min after
  POST_EVENT_VOLATILITY:  30min to 4h after
  BLACKOUT:               Calendar evaluation failed OR the schedule is exhausted
                          (fail-closed)

All event times stored as UTC. Display helpers convert to ET / Amsterdam.

NOTE ON STALENESS: the schedule below is hardcoded (currently 2026 and 2027;
its last event is the Core PCE release of 22 December 2027). Once every
event is in the past, the calendar is EXHAUSTED — there is no future event left
to gate against. Previously that silently reported NORMAL, so all macro event
protection vanished without any error. Now an exhausted calendar fails closed
(BLACKOUT) by default and sets ``snapshot.stale=True`` so the proactive monitor
can alert. Regenerate the schedule yearly (add a new ``build_<year>_calendar``
and list it in ``build_calendar``) or wire a live feed.

This is NOT the calendar the risk gate's macro check reads first: that is
``config/macro_calendar.seed.json`` through ``bot/core/macro_events.py``. The
two are separate lists of the same releases, so a new year goes in both.
``build_2026_calendar`` ran out on 23 December 2026 while the seed already
listed 2027, and the exhaustion alert fired on a gate that was not blind.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from bot.compat import UTC
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from bot.macro.models import (
    MacroEvent,
    MacroEventType,
    MacroRiskState,
    MacroStateSnapshot,
)

ET = ZoneInfo("America/New_York")
AMS = ZoneInfo("Europe/Amsterdam")

# Lockdown window: 30 min before to 30 min after
_LOCKDOWN_BEFORE = timedelta(minutes=30)
_LOCKDOWN_AFTER = timedelta(minutes=30)
# Post-event volatility: 30 min to 4h after
_POST_EVENT_END = timedelta(hours=4)
# Pre-event caution: 24h before
_CAUTION_BEFORE = timedelta(hours=24)


def _et(year: int, month: int, day: int, hour: int = 8, minute: int = 30) -> datetime:
    """Build a UTC datetime from Eastern Time components."""
    return datetime(year, month, day, hour, minute, tzinfo=ET).astimezone(UTC)


def _fomc(year: int, month: int, day: int) -> datetime:
    """FOMC decisions announced at 2:00 PM ET on the second day."""
    return _et(year, month, day, 14, 0)


_MonthDay = tuple[int, int, str]


def _year_events(
    year: int,
    fomc_dates: list[_MonthDay],
    cpi_dates: list[_MonthDay],
    pce_dates: list[_MonthDay],
    nfp_dates: list[_MonthDay],
) -> list[MacroEvent]:
    """One year's events from its four (month, day, month name) tables, sorted."""
    events: list[MacroEvent] = []

    # -- FOMC Rate Decisions (announcement day, 2:00 PM ET) --
    for month, day, name in fomc_dates:
        events.append(MacroEvent(
            event_type=MacroEventType.FOMC_DECISION,
            scheduled_utc=_fomc(year, month, day),
            label=f"FOMC Rate Decision - {name} {year}",
        ))

    # -- CPI Releases (8:30 AM ET) --
    for month, day, name in cpi_dates:
        events.append(MacroEvent(
            event_type=MacroEventType.CPI,
            scheduled_utc=_et(year, month, day),
            label=f"CPI Release - {name} {year}",
        ))

    # -- Core PCE / Personal Income & Outlays (8:30 AM ET) --
    for month, day, name in pce_dates:
        events.append(MacroEvent(
            event_type=MacroEventType.CORE_PCE,
            scheduled_utc=_et(year, month, day),
            label=f"Core PCE - {name} {year}",
        ))

    # -- NFP (8:30 AM ET) --
    for month, day, name in nfp_dates:
        events.append(MacroEvent(
            event_type=MacroEventType.NFP,
            scheduled_utc=_et(year, month, day),
            label=f"Nonfarm Payrolls - {name} {year}",
        ))

    events.sort(key=lambda e: e.scheduled_utc)
    return events


def build_2026_calendar() -> list[MacroEvent]:
    """Return all known 2026 high-impact macro events (2026 only)."""
    return _year_events(
        2026,
        fomc_dates=[
            (1, 28, "January"),
            (3, 18, "March"),
            (5, 7, "May"),
            (6, 17, "June"),
            (7, 29, "July"),
            (9, 16, "September"),
            (10, 28, "October"),
            (12, 9, "December"),
        ],
        cpi_dates=[
            (1, 14, "January"), (2, 11, "February"), (3, 11, "March"),
            (4, 14, "April"), (5, 12, "May"), (6, 10, "June"),
            (7, 14, "July"), (8, 12, "August"), (9, 11, "September"),
            (10, 14, "October"), (11, 10, "November"), (12, 10, "December"),
        ],
        pce_dates=[
            (1, 30, "January"), (2, 27, "February"), (3, 27, "March"),
            (4, 30, "April"), (5, 29, "May"), (6, 25, "June"),
            (7, 30, "July"), (8, 26, "August"), (9, 30, "September"),
            (10, 29, "October"), (11, 25, "November"), (12, 23, "December"),
        ],
        nfp_dates=[
            (1, 9, "January"), (2, 6, "February"), (3, 6, "March"),
            (4, 3, "April"), (5, 1, "May"), (6, 5, "June"),
            (7, 3, "July"), (8, 7, "August"), (9, 4, "September"),
            (10, 2, "October"), (11, 6, "November"), (12, 4, "December"),
        ],
    )


def build_2027_calendar() -> list[MacroEvent]:
    """Return all known 2027 high-impact macro events (2027 only).

    Dates as published on 24 December 2026: the Federal Reserve's FOMC
    calendar (eight meetings, the last on 16-17 November; there is no December
    2027 meeting, and each date is tentative until the meeting before it), the
    BLS schedule for CPI and the Employment Situation, and the BEA schedule
    for Personal Income and Outlays. A month name is the month of the release.
    """
    return _year_events(
        2027,
        fomc_dates=[
            (1, 27, "January"),
            (3, 17, "March"),
            (4, 28, "April"),
            (6, 9, "June"),
            (7, 28, "July"),
            (9, 15, "September"),
            (10, 27, "October"),
            (11, 17, "November"),
        ],
        cpi_dates=[
            (1, 13, "January"), (2, 11, "February"), (3, 10, "March"),
            (4, 13, "April"), (5, 12, "May"), (6, 10, "June"),
            (7, 14, "July"), (8, 11, "August"), (9, 14, "September"),
            (10, 14, "October"), (11, 10, "November"), (12, 10, "December"),
        ],
        pce_dates=[
            (1, 28, "January"), (2, 25, "February"), (3, 31, "March"),
            (4, 29, "April"), (5, 27, "May"), (6, 25, "June"),
            (7, 29, "July"), (8, 25, "August"), (9, 30, "September"),
            (10, 28, "October"), (11, 24, "November"), (12, 22, "December"),
        ],
        nfp_dates=[
            (1, 8, "January"), (2, 5, "February"), (3, 5, "March"),
            (4, 2, "April"), (5, 7, "May"), (6, 4, "June"),
            (7, 2, "July"), (8, 6, "August"), (9, 3, "September"),
            (10, 8, "October"), (11, 5, "November"), (12, 3, "December"),
        ],
    )


def build_calendar() -> list[MacroEvent]:
    """Every year this module carries, in time order: what the engine loads and
    what ``MacroCalendar()`` falls back to. A new year is one more
    ``build_<year>_calendar`` added here, so no caller has to change."""
    events = build_2026_calendar() + build_2027_calendar()
    events.sort(key=lambda e: e.scheduled_utc)
    return events


class MacroCalendar:
    """
    Macro event calendar with risk-state machine.

    The now_fn parameter is a testability hook: inject a frozen clock in tests
    instead of monkeypatching datetime.now.
    """

    def __init__(
        self,
        events: Optional[list[MacroEvent]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        fail_closed_when_stale: bool = True,
    ) -> None:
        self._events: list[MacroEvent] = sorted(
            events or build_calendar(),
            key=lambda e: e.scheduled_utc,
        )
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        # When the schedule is exhausted (had events, all now in the past),
        # fail closed (BLACKOUT) rather than silently reporting NORMAL. An
        # operator who knowingly accepts the gap can set this False; the stale
        # flag (and its alert) still fires regardless.
        self._fail_closed_when_stale = fail_closed_when_stale

    def is_exhausted(self) -> bool:
        """True when the calendar HAD events but none remain in the future.

        An intentionally-empty calendar (no events configured) is NOT exhausted —
        that is an explicit "no macro calendar" choice, not a silently-aged-out
        schedule.
        """
        if not self._events:
            return False
        return self._next_after(self._now_fn()) is None

    def evaluate(self) -> MacroStateSnapshot:
        """Compute the current macro risk state. Fail-closed: exceptions → BLACKOUT,
        marked ``unreadable`` so a reader can tell the crash from an exhausted
        schedule (both are BLACKOUT) and from a real event window."""
        try:
            return self._evaluate_inner()
        except Exception:
            return MacroStateSnapshot(state=MacroRiskState.BLACKOUT, unreadable=True)

    def has_events(self) -> bool:
        """Whether ANY event is loaded. An empty calendar evaluates NORMAL — a
        confident all-clear from no data — and is not `stale` (exhaustion means
        it HAD events); the reader has to ask this separately."""
        return bool(self._events)

    def _evaluate_inner(self) -> MacroStateSnapshot:
        now = self._now_fn()
        if not self._events:
            return MacroStateSnapshot(state=MacroRiskState.NORMAL)

        # Check ALL events for lockdown/post-event (multiple events same day)
        for ev in self._events:
            delta = (now - ev.scheduled_utc).total_seconds()
            before_sec = -_LOCKDOWN_BEFORE.total_seconds()
            after_sec = _LOCKDOWN_AFTER.total_seconds()
            post_end_sec = _POST_EVENT_END.total_seconds()

            # EVENT_LOCKDOWN: -30min to +30min
            if before_sec <= delta <= after_sec:
                return MacroStateSnapshot(
                    state=MacroRiskState.EVENT_LOCKDOWN,
                    active_event=ev,
                    next_event=ev if delta < 0 else self._next_after(now),
                    time_until_next=self._time_until_next(now),
                )

            # POST_EVENT_VOLATILITY: +30min to +4h
            if after_sec < delta <= post_end_sec:
                return MacroStateSnapshot(
                    state=MacroRiskState.POST_EVENT_VOLATILITY,
                    active_event=ev,
                    next_event=self._next_after(now),
                    time_until_next=self._time_until_next(now),
                )

        # PRE_EVENT_CAUTION: within 24h before any event
        for ev in self._events:
            delta = (ev.scheduled_utc - now).total_seconds()
            if 0 < delta <= _CAUTION_BEFORE.total_seconds():
                return MacroStateSnapshot(
                    state=MacroRiskState.PRE_EVENT_CAUTION,
                    next_event=ev,
                    time_until_next=timedelta(seconds=delta),
                )

        # NORMAL — unless the schedule is EXHAUSTED (had events, all now past).
        nxt = self._next_after(now)
        if nxt is None and self._events:
            # No future event remains: macro protection has silently aged out.
            # Fail closed by default (BLACKOUT blocks new entries in the risk
            # engine) and flag stale so the monitor can alert. If the operator
            # opted out of fail-closed, report NORMAL but still mark stale.
            return MacroStateSnapshot(
                state=(
                    MacroRiskState.BLACKOUT
                    if self._fail_closed_when_stale
                    else MacroRiskState.NORMAL
                ),
                stale=True,
            )
        return MacroStateSnapshot(
            state=MacroRiskState.NORMAL,
            next_event=nxt,
            time_until_next=(nxt.scheduled_utc - now) if nxt else None,
        )

    def _next_after(self, now: datetime) -> Optional[MacroEvent]:
        for ev in self._events:
            if ev.scheduled_utc > now:
                return ev
        return None

    def _time_until_next(self, now: datetime) -> Optional[timedelta]:
        nxt = self._next_after(now)
        return (nxt.scheduled_utc - now) if nxt else None

    def upcoming(self, limit: int = 5) -> list[MacroEvent]:
        """Next N events from now, sorted by date."""
        now = self._now_fn()
        return [ev for ev in self._events if ev.scheduled_utc > now][:limit]

    def add_events(self, events: list[MacroEvent]) -> None:
        """Append events and re-sort. Call before engine starts."""
        self._events.extend(events)
        self._events.sort(key=lambda e: e.scheduled_utc)

    @staticmethod
    def format_event_times(event: MacroEvent) -> dict[str, str]:
        """Return formatted times in UTC, ET, and Amsterdam."""
        fmt = "%Y-%m-%d %H:%M"
        utc_dt = event.scheduled_utc.replace(tzinfo=UTC) if event.scheduled_utc.tzinfo is None else event.scheduled_utc
        return {
            "utc": utc_dt.strftime(fmt) + " UTC",
            "et": utc_dt.astimezone(ET).strftime(fmt) + " ET",
            "ams": utc_dt.astimezone(AMS).strftime(fmt) + " AMS",
        }


def macro_state_words(snap, has_events: "bool | None" = None) -> str:
    """The macro state as ONE reading, with the condition behind it, for every
    surface that prints it — the chat card, the risk status pane, the header
    strip and /status each rendered ``snap.state`` alone, so an exhausted
    schedule read "Blackout" (fail-closed) or "Normal" (fail-open) with nothing
    saying that no future event remains, and a crashed evaluation read
    "Blackout" with no reason. ``has_events`` is the calendar's own answer
    (`has_events()`); None means nobody asked, and an empty calendar's NORMAL
    is then left as it is rather than accused.
    """
    try:
        label = str(getattr(snap.state, "value", snap.state)).replace("_", " ").title()
    except Exception:
        return "Unread (the macro state could not be read)"
    if getattr(snap, "unreadable", False):
        return f"{label} (calendar evaluation FAILED — nothing was measured; fail-closed)"
    if getattr(snap, "stale", False):
        return (f"{label} (calendar EXHAUSTED — every scheduled event is in the past, "
                "no future event remains to gate against; regenerate the schedule)")
    if has_events is False:
        return f"{label} (no calendar loaded — no events on the schedule at all)"
    return label


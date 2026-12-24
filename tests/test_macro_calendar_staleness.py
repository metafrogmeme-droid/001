"""
Macro calendar staleness fail-safe (Audit Critical Issue #1).

The macro event schedule is hardcoded (2026 and 2027). Once every event is in the past
the calendar is EXHAUSTED — there is no future event to gate against. Previously
that silently reported NORMAL, so all FOMC/CPI event protection vanished with no
error. The fix routes an exhausted calendar to BLACKOUT (fail-closed) and sets
snapshot.stale=True so the monitor can alert. While future events remain there
is no behaviour change.

THE INCIDENT OF 23 DECEMBER 2026. The engine loaded `build_2026_calendar()`
alone. Its last event was the Core PCE release of 23 December 2026, 13:30 UTC;
from that instant the monitor sent MACRO CALENDAR EXHAUSTED every five minutes
while the risk gate's own calendar (`config/macro_calendar.seed.json`) already
listed 2027. The engine now loads `build_calendar()` (2026 and 2027).
`build_2026_calendar()` is still 2026 only, and stays this file's fixture for a
schedule that has run out.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

from bot.compat import UTC
from bot.macro.calendar import MacroCalendar, build_2026_calendar, build_calendar
from bot.macro.models import MacroEvent, MacroEventType, MacroRiskState


def _clock(dt):
    return lambda: dt


def _cal(now, **kw):
    """The 2026-only schedule: one that is exhausted at EXHAUSTED_NOW."""
    return MacroCalendar(events=build_2026_calendar(), now_fn=_clock(now), **kw)


def _shipped(now, **kw):
    """The schedule the engine loads."""
    return MacroCalendar(events=build_calendar(), now_fn=_clock(now), **kw)


# A timestamp comfortably after the last hardcoded 2026 event.
EXHAUSTED_NOW = datetime(2027, 6, 1, 12, 0, tzinfo=UTC)
# A timestamp while 2026 events still lie in the future (quiet window).
LIVE_NOW = datetime(2026, 6, 29, 12, 0, tzinfo=UTC)
# The morning after the last 2026 event (Core PCE, 23 December 2026 13:30 UTC),
# while the alert was firing on the live bot.
INCIDENT_NOW = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
# The last event of the shipped schedule: Core PCE, 22 December 2027.
LAST_SHIPPED_EVENT = datetime(2027, 12, 22, 13, 30, tzinfo=UTC)


class TestExhaustion:
    def test_exhausted_calendar_fails_closed(self):
        snap = _cal(EXHAUSTED_NOW).evaluate()
        assert snap.state == MacroRiskState.BLACKOUT
        assert snap.stale is True

    def test_is_exhausted_true_when_all_past(self):
        assert _cal(EXHAUSTED_NOW).is_exhausted() is True

    def test_opt_out_reports_normal_but_still_stale(self):
        snap = _cal(EXHAUSTED_NOW, fail_closed_when_stale=False).evaluate()
        assert snap.state == MacroRiskState.NORMAL
        assert snap.stale is True  # flag still set so the alert fires

    def test_empty_calendar_is_not_exhausted(self):
        # An intentionally-empty calendar is an explicit "no calendar" choice,
        # NOT a silently aged-out schedule. (Note: the constructor's
        # `events or build_...` fallback treats [] as "use default", so build a
        # real empty calendar by clearing _events directly.)
        cal = MacroCalendar(now_fn=_clock(EXHAUSTED_NOW))
        cal._events = []
        assert cal.is_exhausted() is False
        snap = cal.evaluate()
        assert snap.state == MacroRiskState.NORMAL
        assert snap.stale is False


class TestNoRegressionWhileLive:
    def test_future_events_not_exhausted(self):
        assert _cal(LIVE_NOW).is_exhausted() is False

    def test_quiet_window_still_normal(self):
        # Mid-2026 with events ahead → NORMAL, never stale, never blacked out.
        snap = _cal(LIVE_NOW).evaluate()
        assert snap.stale is False
        assert snap.state in (
            MacroRiskState.NORMAL,
            MacroRiskState.PRE_EVENT_CAUTION,
            MacroRiskState.EVENT_LOCKDOWN,
            MacroRiskState.POST_EVENT_VOLATILITY,
        )

    def test_lockdown_still_fires_near_event(self):
        # Build a single event and freeze the clock inside its lockdown window.
        ev = MacroEvent(
            event_type=MacroEventType.CPI,
            scheduled_utc=datetime(2026, 6, 10, 12, 30, tzinfo=UTC),
            label="CPI test",
        )
        now = ev.scheduled_utc + timedelta(minutes=5)
        cal = MacroCalendar(events=[ev], now_fn=_clock(now))
        snap = cal.evaluate()
        assert snap.state == MacroRiskState.EVENT_LOCKDOWN
        assert snap.stale is False


class TestMonitorAlert:
    def _mon(self, exhausted: bool):
        from bot.core.proactive_monitor import ProactiveMonitor
        now = EXHAUSTED_NOW if exhausted else LIVE_NOW
        eng = SimpleNamespace(macro_calendar=_cal(now))
        return ProactiveMonitor(eng)

    def test_alert_fires_when_exhausted(self):
        a = self._mon(exhausted=True)._check_macro_calendar_stale()
        assert len(a) == 1
        assert a[0].alert_type == "MACRO_CALENDAR_STALE"
        assert a[0].severity == "CRITICAL"

    def test_no_alert_while_live(self):
        assert self._mon(exhausted=False)._check_macro_calendar_stale() == []

    def test_no_calendar_no_alert(self):
        from bot.core.proactive_monitor import ProactiveMonitor
        mon = ProactiveMonitor(SimpleNamespace())
        assert mon._check_macro_calendar_stale() == []


class TestTheShippedScheduleCovers2027:
    """Both arms at each instant: the 2026-only schedule is exhausted, the
    shipped one is not, so the difference is the 2027 events and nothing else."""

    def test_the_2026_only_schedule_was_exhausted_at_the_incident(self):
        assert _cal(INCIDENT_NOW).is_exhausted() is True
        snap = _cal(INCIDENT_NOW).evaluate()
        assert snap.state == MacroRiskState.BLACKOUT and snap.stale is True

    def test_the_shipped_schedule_is_not_exhausted_at_the_incident(self):
        cal = _shipped(INCIDENT_NOW)
        assert cal.is_exhausted() is False
        snap = cal.evaluate()
        assert snap.stale is False
        assert snap.state == MacroRiskState.NORMAL
        assert snap.next_event.label == "Nonfarm Payrolls - January 2027"
        assert snap.next_event.scheduled_utc == datetime(2027, 1, 8, 13, 30, tzinfo=UTC)

    def test_the_default_schedule_is_the_shipped_one(self):
        # `MacroCalendar()` with no events is what the website's macro block builds.
        cal = MacroCalendar(now_fn=_clock(INCIDENT_NOW))
        assert cal._events == build_calendar()
        assert cal.is_exhausted() is False

    def test_mid_2027_is_live_on_the_shipped_schedule(self):
        # EXHAUSTED_NOW is exhausted for the 2026-only schedule, by construction.
        assert _cal(EXHAUSTED_NOW).is_exhausted() is True
        assert _shipped(EXHAUSTED_NOW).is_exhausted() is False
        assert _shipped(EXHAUSTED_NOW).evaluate().stale is False

    def test_a_2027_event_locks_down(self):
        # Five minutes after the FOMC announcement of 17 November 2027.
        snap = _shipped(datetime(2027, 11, 17, 19, 5, tzinfo=UTC)).evaluate()
        assert snap.state == MacroRiskState.EVENT_LOCKDOWN
        assert snap.active_event.label == "FOMC Rate Decision - November 2027"

    def test_the_shipped_schedule_runs_out_after_its_last_event_and_fails_closed(self):
        """The fail-safe is unchanged: one second before the last event the
        schedule is live, and once that event's windows have passed it is
        BLACKOUT and stale."""
        assert _shipped(LAST_SHIPPED_EVENT - timedelta(seconds=1)).is_exhausted() is False
        after = LAST_SHIPPED_EVENT + timedelta(hours=5)
        assert _shipped(after).is_exhausted() is True
        snap = _shipped(after).evaluate()
        assert snap.state == MacroRiskState.BLACKOUT and snap.stale is True
        opted_out = _shipped(after, fail_closed_when_stale=False).evaluate()
        assert opted_out.state == MacroRiskState.NORMAL and opted_out.stale is True


class TestMonitorAlertOnTheShippedSchedule:
    def _alerts(self, cal):
        from bot.core.proactive_monitor import ProactiveMonitor
        return ProactiveMonitor(SimpleNamespace(macro_calendar=cal))._check_macro_calendar_stale()

    def test_no_alert_at_the_incident_on_the_shipped_schedule(self):
        assert self._alerts(_shipped(INCIDENT_NOW)) == []

    def test_the_2026_only_schedule_is_what_alerted(self):
        a = self._alerts(_cal(INCIDENT_NOW))
        assert [x.alert_type for x in a] == ["MACRO_CALENDAR_STALE"]

    def test_the_alert_still_fires_when_the_shipped_schedule_runs_out(self):
        a = self._alerts(_shipped(LAST_SHIPPED_EVENT + timedelta(hours=5)))
        assert [x.alert_type for x in a] == ["MACRO_CALENDAR_STALE"]
        assert a[0].severity == "CRITICAL"


def test_the_engine_loads_the_shipped_schedule_and_does_not_alert():
    """The drive: the calendar the real engine builds, read at the incident
    instant by the real monitor check. It keeps the fail-closed setting on."""
    from bot.core.engine import RuneClawEngine
    from bot.core.proactive_monitor import ProactiveMonitor

    eng = RuneClawEngine()
    cal = eng.macro_calendar
    assert cal._events == build_calendar()
    assert cal._fail_closed_when_stale is True
    cal._now_fn = _clock(INCIDENT_NOW)
    assert cal.is_exhausted() is False
    assert ProactiveMonitor(eng)._check_macro_calendar_stale() == []
    # CONTROL: the same engine on the 2026-only schedule is the incident.
    eng.macro_calendar = _cal(INCIDENT_NOW)
    assert len(ProactiveMonitor(eng)._check_macro_calendar_stale()) == 1

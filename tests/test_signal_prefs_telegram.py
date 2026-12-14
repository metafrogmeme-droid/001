"""Per-source signal switches on Telegram: who a public signal is sent to.

The website holds the switches (``app/lib/signal_prefs.js``); the bot reads
who switched a source off (``bot/core/signal_prefs.py``) and leaves those
chats out of that source's public alerts, text and picture alike, because
both ask ``ProactiveMonitor._recipients_for``. Everything else is exactly as
before: an alert outside the registry, an admin alert, a person's own alert,
and every alert while nothing readable has come back.

Driven through ``_dispatch`` with a planted watch list, as
``tests/test_alert_audience.py`` does, and through the cache with a planted
fetch. Each refusal sits beside the send it guards.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from bot.core.proactive_monitor import Alert, ProactiveMonitor
from bot.core.signal_prefs import SignalPrefs


@pytest.fixture
def operators():
    import dataclasses

    from bot.config import CONFIG
    original = CONFIG.telegram

    def _set(chat_id="", admin_ids=""):
        object.__setattr__(CONFIG, "telegram", dataclasses.replace(
            original, chat_id=chat_id, admin_ids=admin_ids))

    yield _set
    object.__setattr__(CONFIG, "telegram", original)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _prefs(answer, clock=None):
    """A cache that has read ``answer`` once (or failed to, for an exception)."""
    def fetch():
        if isinstance(answer, BaseException):
            raise answer
        return answer
    p = SignalPrefs(fetch, clock=clock or Clock())
    p.refresh()
    return p


def _monitor(chats, prefs=None, admin_fn=None, event_fn=None) -> ProactiveMonitor:
    m = ProactiveMonitor.__new__(ProactiveMonitor)
    m._enabled_chats = set(chats)
    m._chart_fn = None
    m._admin_fn = admin_fn
    if prefs is not None:
        m.set_signal_prefs(prefs)
    if event_fn is not None:
        m.set_signal_event_fn(event_fn)
    return m


def _sent(monitor, alert) -> list:
    got: list = []

    async def send_fn(chat_id, msg, *a):
        got.append(str(chat_id))

    asyncio.run(monitor._dispatch(alert, send_fn))
    return sorted(got)


def _alert(alert_type="TRADE_SIGNAL", audience="all", **kw):
    return Alert(alert_type=alert_type, severity="INFO", title=kw.pop("title", "Signal: BTC/USDT"),
                 body="body", audience=audience, dedup_key=kw.pop("dedup_key", "k1"), **kw)


CHATS = {"111", "222", "333"}


# ── the filter ───────────────────────────────────────────────────────────

def test_a_chat_that_switched_a_source_off_does_not_get_it(operators):
    operators()
    m = _monitor(CHATS, _prefs({"engine": ["222"], "v21": []}))
    assert _sent(m, _alert("TRADE_SIGNAL")) == ["111", "333"]
    # The other source, which nobody switched off, reaches everyone.
    assert _sent(m, _alert("V21_FLIP", title="v2.1 flip: BTC")) == ["111", "222", "333"]


def test_the_picture_goes_where_the_text_went(operators):
    """The signal card image is sent to ``_recipients_for`` (alerts_monitor):
    the one reading, so a switched-off chat gets neither."""
    operators()
    m = _monitor(CHATS, _prefs({"engine": ["222"], "v21": []}))
    assert sorted(m._recipients_for(_alert("TRADE_SIGNAL"))) == ["111", "333"]
    import inspect

    from bot.skills import alerts_monitor
    src = inspect.getsource(alerts_monitor)
    assert "self.monitor._recipients_for(alert)" in src


def test_an_alert_outside_the_registry_behaves_as_before(operators):
    operators()
    m = _monitor(CHATS, _prefs({"engine": ["111", "222", "333"], "v21": ["111"]}))
    assert _sent(m, _alert("VOLUME_SPIKE", title="Volume spike")) == ["111", "222", "333"]


def test_admin_and_person_scoped_alerts_are_not_touched(operators):
    operators()
    prefs = _prefs({"engine": ["222", "111"], "v21": []})
    m = _monitor(CHATS, prefs, admin_fn=lambda c: c == "222")
    # A re-offer goes to the operator, who switched engine off: still sent.
    assert _sent(m, _alert("TRADE_SIGNAL", audience="admin")) == ["222"]
    # A person's own alert goes to its owner whatever they switched.
    assert _sent(m, _alert("TRADE_SIGNAL", user_id="111")) == ["111"]
    # The other arm: the same public alert leaves both out.
    assert _sent(m, _alert("TRADE_SIGNAL")) == ["333"]


def test_without_a_cache_or_before_any_answer_everyone_gets_it(operators, caplog):
    operators()
    assert _sent(_monitor(CHATS), _alert("TRADE_SIGNAL")) == ["111", "222", "333"]
    with caplog.at_level(logging.WARNING, logger="bot.core.signal_prefs"):
        never = _prefs(ConnectionError("refused"))
    assert never.off_for("engine") is None, "a failed first read became an empty set"
    assert _sent(_monitor(CHATS, never), _alert("TRADE_SIGNAL")) == ["111", "222", "333"]
    warn = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warn) == 1 and "ConnectionError" in warn[0].getMessage()


# ── the cache ────────────────────────────────────────────────────────────

def test_a_failed_read_keeps_the_last_answer_and_warns_once(caplog):
    clock = Clock()
    answers: list = [{"engine": ["222"], "v21": []}, TimeoutError(), OSError(), {"engine": [], "v21": ["9"]}]

    def fetch():
        a = answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a

    p = SignalPrefs(fetch, clock=clock)
    assert p.refresh() is True
    assert p.off_for("engine") == frozenset({"222"})
    with caplog.at_level(logging.WARNING, logger="bot.core.signal_prefs"):
        assert p.refresh() is False
        assert p.refresh() is False
    assert p.off_for("engine") == frozenset({"222"}), "a failed read dropped the last good answer"
    warn = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warn) == 1, "one WARNING per failure streak"
    assert "TimeoutError" in warn[0].getMessage()
    assert p.refresh() is True
    assert p.off_for("engine") == frozenset()
    assert p.off_for("v21") == frozenset({"9"})
    assert p.off_for("patterns") is None, "a source the answer did not name became 'nobody'"


@pytest.mark.parametrize("bad", [None, [], {"engine": "222"}, {"engine": [222]}, {"engine": [""]}, {1: []}])
def test_an_answer_in_a_shape_the_website_does_not_send_is_unreadable(bad):
    p = _prefs(bad)
    assert p.off_for("engine") is None


def test_stale_after_a_minute_and_a_noted_switch_holds_until_the_next_read():
    clock = Clock()
    p = _prefs({"engine": [], "v21": []}, clock)
    assert p.stale() is False
    clock.t += 59
    assert p.stale() is False
    clock.t += 2
    assert p.stale() is True
    p.note("222", "engine", telegram=False)
    assert p.off_for("engine") == frozenset({"222"})
    p.note("222", "engine", telegram=True)
    assert p.off_for("engine") == frozenset()


def test_a_dispatch_starts_a_refresh_only_when_stale(operators):
    operators()
    clock = Clock()
    calls: list = []

    def fetch():
        calls.append(1)
        return {"engine": [], "v21": []}

    p = SignalPrefs(fetch, clock=clock)
    p.refresh()
    m = _monitor(CHATS, p)
    _sent(m, _alert("TRADE_SIGNAL"))
    assert len(calls) == 1, "a fresh copy was read again on the alert path"
    clock.t += 61
    _sent(m, _alert("TRADE_SIGNAL"))
    import time
    for _ in range(100):
        if len(calls) == 2:
            break
        time.sleep(0.01)
    assert len(calls) == 2, "a stale copy was not refreshed"


# ── the hand-over for signal email ───────────────────────────────────────

def test_a_public_signal_is_handed_over_once_with_its_title_never_its_body(operators):
    operators()
    got: list = []
    m = _monitor(CHATS, _prefs({"engine": ["111", "222", "333"], "v21": []}),
                 admin_fn=lambda c: c == "222", event_fn=lambda *a: got.append(a))
    _sent(m, _alert("TRADE_SIGNAL", dedup_key="sig-BTC-1"))
    assert len(got) == 1, "handed over even though nobody on Telegram gets it: email is separate"
    source, key, title, at = got[0]
    assert (source, key, title) == ("engine", "sig-BTC-1", "Signal: BTC/USDT")
    assert "body" not in got[0]
    assert at.endswith("+00:00") or at.endswith("Z")
    got.clear()
    _sent(m, _alert("TRADE_SIGNAL", audience="admin"))
    _sent(m, _alert("TRADE_SIGNAL", user_id="111"))
    _sent(m, _alert("VOLUME_SPIKE"))
    _sent(m, _alert("TRADE_SIGNAL", dedup_key=""))
    assert got == [], "an admin, personal, unregistered or keyless alert was handed over"


def test_a_hand_over_that_fails_never_stops_the_send(operators):
    operators()

    def boom(*a):
        raise RuntimeError("website down")

    m = _monitor(CHATS, event_fn=boom)
    assert _sent(m, _alert("V21_FLIP", title="v2.1 flip: BTC")) == ["111", "222", "333"]


def test_the_website_reads_raise_a_reading_never_an_empty_map(monkeypatch):
    from bot.utils import website_sync as ws
    monkeypatch.setattr(ws, "SYNC_SECRET", "")
    monkeypatch.delenv("BOT_SYNC_SECRET", raising=False)
    with pytest.raises(ws.SignalPrefsUnreadable) as e:
        ws.fetch_signal_telegram_off()
    assert e.value.reading == "NotConfigured"
    with pytest.raises(ws.SignalPrefsUnreadable):
        ws.fetch_member_signal_prefs("123")

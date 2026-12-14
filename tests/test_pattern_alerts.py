"""Pattern alerts: opt-in per chat, off by default, deduped, capped, and
silent whenever the flag is off or the feed is not a valid fresh reading.

What each test proves:

* a chat with no saved choice is off, and "on" is written to the bot's own
  file (never to the feed's ``patterns/`` directory);
* nothing is sent while ``PATTERN_SIGNALS_ENABLED`` is off, whatever the chats
  chose;
* nothing is sent from an absent, stale or invalid feed;
* a signal is sent to a chat once, and that survives a reload;
* a chat gets at most five a UTC day;
* a signal decided long before the chat opted in is not sent, nor a closed one;
* a failed send is not recorded as sent;
* an unreadable choices file sends nothing and is not overwritten.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from bot.patterns import alerts, feed

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "patterns"
H4 = 4 * 3600 * 1000


def _doc():
    return json.loads((FIXTURES / "signals.valid.json").read_text())


NOW = _doc()["generated_at"] + 60_000


def _write_store(root: Path, doc=None) -> None:
    d = root / "patterns"
    d.mkdir(parents=True, exist_ok=True)
    (d / "signals.json").write_text(json.dumps(doc if doc is not None else _doc()))


def _many(n: int):
    """``n`` open copies of the newest signal, distinct ids."""
    doc = _doc()
    base = doc["signals"][0]
    doc["signals"] = []
    for i in range(n):
        s = copy.deepcopy(base)
        s["id"] = f"pat-copy-{i}"
        doc["signals"].append(s)
    return doc


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    return tmp_path


class _Sender:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.calls = []

    async def __call__(self, chat_id, card):
        self.calls.append((chat_id, card["id"]))
        return self.ok


def _pass(sender, now=NOW):
    return asyncio.run(alerts.alert_pass(sender, now_ms=now))


def test_a_chat_is_off_until_it_says_on(env):
    assert alerts.is_on("100") is False
    saved = alerts.set_alerts("100", True, now_ms=NOW)
    assert saved is True
    assert alerts.is_on("100") is True
    path = alerts.prefs_path()
    assert path == env / "pattern_alerts.json"
    assert path.parent != feed.store_dir()
    assert alerts.set_alerts("100", False, now_ms=NOW) is True
    assert alerts.is_on("100") is False


def test_nothing_is_sent_while_the_flag_is_off(env, monkeypatch):
    _write_store(env)
    alerts.set_alerts("100", True, now_ms=NOW - 60_000)
    for value in ("", "0", "false", "yes", "on", "enabled"):
        monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", value)
        sender = _Sender()
        assert _pass(sender) == 0
        assert sender.calls == []
    monkeypatch.delenv("PATTERN_SIGNALS_ENABLED")
    sender = _Sender()
    assert _pass(sender) == 0 and sender.calls == []


def test_the_same_chat_and_feed_do_send_when_the_flag_is_on(env):
    _write_store(env)
    alerts.set_alerts("100", True, now_ms=NOW - 60_000)
    sender = _Sender()
    assert _pass(sender) == 1
    assert sender.calls == [("100", "pat-20261213T1200Z-btc-flag")]


@pytest.mark.parametrize("state", ["absent", "stale", "invalid"])
def test_nothing_is_sent_from_a_feed_that_is_not_ok(env, state):
    alerts.set_alerts("100", True, now_ms=NOW - 60_000)
    now = NOW
    if state == "stale":
        _write_store(env)
        now = _doc()["generated_at"] + feed.STALE_AFTER_MS + 1
    elif state == "invalid":
        doc = _doc()
        doc["signals"][0]["qty"] = 1
        _write_store(env, doc)
    sender = _Sender()
    assert _pass(sender, now) == 0
    assert sender.calls == []


def test_a_signal_is_sent_once_and_that_survives_a_reload(env):
    _write_store(env)
    alerts.set_alerts("100", True, now_ms=NOW - 60_000)
    first = _Sender()
    assert _pass(first) == 1
    again = _Sender()
    assert _pass(again) == 0
    saved = json.loads(alerts.prefs_path().read_text())
    assert "pat-20261213T1200Z-btc-flag" in saved["chats"]["100"]["sent"]


def test_at_most_five_a_day_then_the_rest_tomorrow(env):
    _write_store(env, _many(7))
    alerts.set_alerts("100", True, now_ms=NOW - 60_000)
    sender = _Sender()
    assert _pass(sender) == alerts.DAILY_CAP == 5
    assert _pass(_Sender()) == 0
    tomorrow = NOW + 24 * 3600 * 1000
    later = _many(7)
    # The same seven signals, still open, re-published fresh for tomorrow.
    shift = 24 * 3600 * 1000
    later["generated_at"] += shift
    later["candle_close_ts"] += shift
    for s in later["signals"]:
        s["decision_close_ts"] += shift
        for row in s["candles"]:
            row[0] += shift
        for line in s["lines"]:
            for p in line["points"]:
                p[0] += shift
        for p in s["pivots"]:
            p["ts"] += shift
    _write_store(env, later)
    nxt = _Sender()
    assert _pass(nxt, tomorrow) == 2
    assert {c[1] for c in nxt.calls}.isdisjoint({c[1] for c in sender.calls})


def test_two_chats_each_have_their_own_cap_and_record(env):
    _write_store(env, _many(3))
    alerts.set_alerts("100", True, now_ms=NOW - 60_000)
    alerts.set_alerts("200", True, now_ms=NOW - 60_000)
    alerts.set_alerts("300", False, now_ms=NOW - 60_000)
    sender = _Sender()
    assert _pass(sender) == 6
    assert {c[0] for c in sender.calls} == {"100", "200"}


def test_an_old_or_closed_signal_is_not_sent(env):
    _write_store(env)
    # Opted in after the 12:00 decision by more than one 4h step: the 12:00
    # signal is older than the opt-in allows.
    alerts.set_alerts("100", True, now_ms=_doc()["signals"][0]["decision_close_ts"] + H4 + 1)
    sender = _Sender()
    assert _pass(sender) == 0
    doc = _doc()
    for s in doc["signals"]:
        s["status"] = "closed"
    _write_store(env, doc)
    alerts.set_alerts("200", True, now_ms=NOW - 60_000)
    sender = _Sender()
    assert _pass(sender) == 0


def test_a_failed_send_is_not_recorded(env):
    _write_store(env)
    alerts.set_alerts("100", True, now_ms=NOW - 60_000)
    assert _pass(_Sender(ok=False)) == 0
    retry = _Sender()
    assert _pass(retry) == 1


def test_an_unreadable_choices_file_sends_nothing_and_is_kept(env):
    _write_store(env)
    path = alerts.prefs_path()
    path.write_text("{not json")
    sender = _Sender()
    assert _pass(sender) == 0
    assert sender.calls == []
    assert alerts.is_on("100") is None
    assert alerts.set_alerts("100", True, now_ms=NOW) is False
    assert path.read_text() == "{not json"


def test_the_feed_files_are_never_written(env):
    _write_store(env)
    store = env / "patterns"
    before = {p.name: p.read_bytes() for p in store.iterdir()}
    alerts.set_alerts("100", True, now_ms=NOW - 60_000)
    _pass(_Sender())
    after = {p.name: p.read_bytes() for p in store.iterdir()}
    assert before == after

"""Each 90m reading goes to the website on its own route, beside the 4h board.

The website is a separate process: it cannot ask the bot's feed, so the bot
pushes each snapshot over the shared-secret sync channel, as it pushes the
4h board. ``POST /api/bot/sync/v21-90m`` replaces the held 90m block and
nothing else (``app/routes/sync.js``). No secret or no website: nothing is
posted. The push is started by the feed loop only, and the feed loop only
while the flag is on (``tests/test_v21_90m_telegram.py``).
"""
from __future__ import annotations

import threading

import pytest

from bot.utils import website_sync

SNAPSHOT = {"v": 1, "strategy": "v2.1 90m", "rows": [], "record": {"status": "pending"}}


def test_a_reading_is_posted_on_its_own_route(monkeypatch):
    posted: list = []
    monkeypatch.setattr(website_sync, "_post",
                        lambda path, data, **kw: posted.append((path, data, kw)) or {"ok": True})
    assert website_sync.sync_v21_90m(SNAPSHOT) is True
    assert posted == [("/api/bot/sync/v21-90m", {"v21_90m": SNAPSHOT}, {
        "retries": 3, "backoff": website_sync._COLD_START_BACKOFF,
        "timeout": website_sync._COLD_START_TIMEOUT})]


@pytest.mark.parametrize("answer", [None, {}, {"ok": False}, {"error": "x"}])
def test_a_post_the_website_did_not_take_is_not_reported_as_synced(monkeypatch, answer):
    monkeypatch.setattr(website_sync, "_post", lambda path, data, **kw: answer)
    assert website_sync.sync_v21_90m(SNAPSHOT) is False


def test_with_no_sync_secret_nothing_is_posted(monkeypatch):
    posted: list = []
    monkeypatch.delenv("BOT_SYNC_SECRET", raising=False)
    monkeypatch.setattr(website_sync, "SYNC_SECRET", "")
    monkeypatch.setattr(website_sync, "sync_v21_90m", posted.append)
    threads_before = threading.active_count()
    website_sync.sync_v21_90m_in_background(SNAPSHOT)
    assert posted == [] and threading.active_count() == threads_before


def test_with_no_website_nothing_is_posted(monkeypatch):
    posted: list = []
    monkeypatch.setenv("BOT_SYNC_SECRET", "a-test-value")
    monkeypatch.setattr(website_sync, "WEBSITE_URL", "")
    monkeypatch.setattr(website_sync, "sync_v21_90m", posted.append)
    website_sync.sync_v21_90m_in_background(SNAPSHOT)
    assert posted == []


def test_with_a_secret_the_reading_is_posted_off_the_callers_thread(monkeypatch):
    posted: list = []
    done = threading.Event()

    def record(block):
        posted.append((block, threading.current_thread().name))
        done.set()

    monkeypatch.setenv("BOT_SYNC_SECRET", "a-test-value")
    monkeypatch.setattr(website_sync, "WEBSITE_URL", "https://example.invalid")
    monkeypatch.setattr(website_sync, "sync_v21_90m", record)
    website_sync.sync_v21_90m_in_background(SNAPSHOT)
    assert done.wait(5)
    assert posted == [(SNAPSHOT, "v21-90m-sync")]
    assert threading.current_thread().name != "v21-90m-sync"


def test_the_4h_push_is_unchanged(monkeypatch):
    posted: list = []
    monkeypatch.setattr(website_sync, "_post",
                        lambda path, data, **kw: posted.append((path, data)) or {"ok": True})
    website_sync.sync_v21({"v": 1})
    assert posted == [("/api/bot/sync/scan", {"v21_only": True, "v21": {"v": 1}})]
